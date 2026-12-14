#!/usr/bin/env bash
# Tests for scripts/git/guard-mass-delete.sh
# Run: bash tests/test_guard_mass_delete.sh
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
GUARD_SCRIPT="$SCRIPT_DIR/scripts/git/guard-mass-delete.sh"
PASS=0
FAIL=0

# Create a temporary git repo for testing
TMPDIR=$(mktemp -d)
trap 'rm -rf "$TMPDIR"' EXIT

setup_repo() {
    rm -rf "$TMPDIR/repo"
    mkdir -p "$TMPDIR/repo"
    cd "$TMPDIR/repo"
    git init -q
    # Disable global hooks (avoids master-commit protection in test repos)
    git config core.hooksPath /dev/null
    # Create 100 tracked files
    for i in $(seq 1 100); do
        echo "content $i" > "file$i.txt"
    done
    git add .
    git commit -q -m "initial: 100 files"
}

assert_pass() {
    local desc="$1"
    shift
    # Run in subshell because guard calls exit 1 (not return 1)
    # shellcheck disable=SC1090  # dynamic source path is intentional in tests
    if (source "$GUARD_SCRIPT" && "$@") 2>/dev/null; then
        PASS=$((PASS + 1))
        echo "  ✓ $desc"
    else
        FAIL=$((FAIL + 1))
        echo "  ✗ $desc (expected pass, got fail)"
    fi
}

assert_fail() {
    local desc="$1"
    shift
    # Run in subshell because guard calls exit 1 (not return 1)
    # shellcheck disable=SC1090  # dynamic source path is intentional in tests
    if (source "$GUARD_SCRIPT" && "$@") 2>/dev/null; then
        FAIL=$((FAIL + 1))
        echo "  ✗ $desc (expected fail, got pass)"
    else
        PASS=$((PASS + 1))
        echo "  ✓ $desc"
    fi
}

echo "=== guard_mass_delete_staged tests ==="

# Test 1: Small deletion passes
setup_repo
git rm -q file1.txt file2.txt file3.txt
echo "Test 1: Small deletion (3 files) passes"
assert_pass "3 files below threshold" guard_mass_delete_staged

# Test 2: Large deletion blocked
setup_repo
for i in $(seq 1 60); do
    git rm -q "file$i.txt"
done
echo "Test 2: Large deletion (60 files) blocked"
assert_fail "60 files above threshold=50" guard_mass_delete_staged

# Test 3: Custom threshold
setup_repo
for i in $(seq 1 10); do
    git rm -q "file$i.txt"
done
echo "Test 3: Custom threshold (MASS_DELETE_THRESHOLD=5)"
MASS_DELETE_THRESHOLD=5 assert_fail "10 files above threshold=5" guard_mass_delete_staged

# Test 4: Bypass with ALLOW_MASS_DELETE
setup_repo
for i in $(seq 1 60); do
    git rm -q "file$i.txt"
done
echo "Test 4: Bypass env var"
ALLOW_MASS_DELETE=1 assert_pass "60 files allowed with ALLOW_MASS_DELETE=1" guard_mass_delete_staged

# Test 5: Exactly at threshold passes
setup_repo
for i in $(seq 1 50); do
    git rm -q "file$i.txt"
done
echo "Test 5: Exactly at threshold (50 files)"
assert_pass "50 files at threshold=50 passes (> not >=)" guard_mass_delete_staged

echo ""
echo "=== guard_mass_delete_commit tests ==="

# Test 6: Commit with small deletion passes
setup_repo
git rm -q file1.txt file2.txt
git commit -q -m "delete 2 files"
COMMIT=$(git rev-parse HEAD)
echo "Test 6: Commit deleting 2 files passes"
assert_pass "commit with 2 deletions" guard_mass_delete_commit "$COMMIT"

# Test 7: Commit with large deletion blocked
setup_repo
for i in $(seq 1 60); do
    git rm -q "file$i.txt"
done
git commit -q -m "delete 60 files"
COMMIT=$(git rev-parse HEAD)
echo "Test 7: Commit deleting 60 files blocked"
assert_fail "commit with 60 deletions" guard_mass_delete_commit "$COMMIT"

# Test 8: Commit that only renames 60 files passes (diff-tree -M)
setup_repo
mkdir moved
for i in $(seq 1 60); do
    git mv "file$i.txt" "moved/file$i.txt"
done
git commit -q -m "move 60 files"
COMMIT=$(git rev-parse HEAD)
echo "Test 8: Commit renaming 60 files passes"
assert_pass "rename-only commit is not a mass deletion" guard_mass_delete_commit "$COMMIT"

echo ""
echo "=== rename and phantom tests (staged) ==="

# Test 9: Staged rename batch passes (diff -M)
setup_repo
mkdir moved
for i in $(seq 1 60); do
    git mv "file$i.txt" "moved/file$i.txt"
done
echo "Test 9: Staged rename of 60 files passes"
assert_pass "staged git mv batch is not a mass deletion" guard_mass_delete_staged

# Test 10: Phantom deletions (in index, still on disk) are blocked
setup_repo
for i in $(seq 1 10); do
    git rm -q --cached "file$i.txt"
done
echo "Test 10: Phantom deletions above PHANTOM_DELETE_THRESHOLD blocked"
PHANTOM_DELETE_THRESHOLD=5 assert_fail "10 phantom deletions above threshold=5" guard_mass_delete_staged
PHANTOM_DELETE_THRESHOLD=5 ALLOW_MASS_DELETE=1 assert_fail "ALLOW_MASS_DELETE does not bypass the phantom check" guard_mass_delete_staged
PHANTOM_DELETE_THRESHOLD=5 ALLOW_UNTRACK=1 assert_pass "ALLOW_UNTRACK=1 allows an intentional untrack" guard_mass_delete_staged
assert_pass "10 phantom deletions under default threshold=100" guard_mass_delete_staged

# Test 11: Only explicitly approved untracks leave the deletion count
setup_repo
for i in $(seq 1 40); do
    git rm -q --cached "file$i.txt"
done
for i in $(seq 41 60); do
    git rm -q "file$i.txt"
done
echo "Test 11: 40 phantom + 20 real deletions require explicit untrack approval"
assert_fail "unapproved phantoms still count toward MASS_DELETE_THRESHOLD" guard_mass_delete_staged
ALLOW_UNTRACK=1 assert_pass "approved untracks leave only 20 real deletions" guard_mass_delete_staged
MASS_DELETE_THRESHOLD=10 ALLOW_UNTRACK=1 assert_fail "untrack approval does not bypass real deletions" guard_mass_delete_staged

# Test 11b: The default phantom threshold must not open a 51-100 deletion gap
setup_repo
for i in $(seq 1 99); do
    git rm -q --cached "file$i.txt"
done
echo "Test 11b: 99 phantom deletions blocked by the default mass-deletion limit"
assert_fail "99 phantoms cannot silently remove tracked files" guard_mass_delete_staged
ALLOW_UNTRACK=1 assert_pass "99 intentional untracks require approval" guard_mass_delete_staged

# Test 11c: A commit cannot prove an untrack from current local disk state
setup_repo
for i in $(seq 101 120); do
    echo "content $i" > "file$i.txt"
done
git add . && git commit -q -m "add 20 more files"
git rm -q --cached -- '*.txt'
echo "Test 11c: Large intentional untracks need separate commit and push approvals"
assert_fail "120 untracks require phantom approval" guard_mass_delete_staged
ALLOW_UNTRACK=1 assert_pass "120 approved untracks pass staged guard" guard_mass_delete_staged
git commit -q -m "untrack 120 files"
COMMIT=$(git rev-parse HEAD)
ALLOW_UNTRACK=1 assert_fail "pre-push cannot infer intent from local files" guard_mass_delete_commit "$COMMIT"
ALLOW_MASS_DELETE=1 assert_pass "explicit push approval permits intentional untrack commit" guard_mass_delete_commit "$COMMIT"

# Test 12: Non-ASCII phantom paths are still recognised (core.quotePath)
setup_repo
for i in $(seq 1 10); do
    echo "x" > "café$i.md"
done
git add . && git commit -q -m "non-ascii names"
for i in $(seq 1 10); do
    git rm -q --cached "café$i.md"
done
echo "Test 12: Non-ASCII phantom deletions are classified as phantoms"
PHANTOM_DELETE_THRESHOLD=5 ALLOW_MASS_DELETE=1 assert_fail "quoted paths do not escape the phantom check" guard_mass_delete_staged
MASS_DELETE_THRESHOLD=5 ALLOW_UNTRACK=1 assert_pass "non-ASCII untrack is not counted as real deletion" guard_mass_delete_staged

# Test 13: quotePath=false still quotes special characters; use literal paths
setup_repo
for name in 'quote"name' 'back\slash' $'tab\tname' $'line\nname'; do
    printf 'special path\n' > "$name"
done
git add . && git commit -q -m "special names"
for name in 'quote"name' 'back\slash' $'tab\tname' $'line\nname'; do
    git rm -q --cached -- "$name"
done
echo "Test 13: Special-character phantom paths stay literal"
PHANTOM_DELETE_THRESHOLD=2 ALLOW_MASS_DELETE=1 assert_fail "special paths do not bypass phantom refusal" guard_mass_delete_staged
MASS_DELETE_THRESHOLD=2 ALLOW_UNTRACK=1 assert_pass "special-character untracks are recognised" guard_mass_delete_staged

# Test 14: stale scope declarations must never bypass the selected index
setup_repo
for i in $(seq 1 60); do
    git rm -q "file$i.txt"
done
echo "Test 14: Scope declarations cannot hide real staged deletions"
GIT_SAFE_COMMIT_SCOPED_FILES="" GIT_SAFE_COMMIT_SCOPED_DELETIONS="" \
    assert_fail "empty stale scope does not bypass 60 deletions" guard_mass_delete_staged
GIT_SAFE_COMMIT_SCOPED_FILES="file99.txt" \
    assert_fail "unset deletion declaration does not bypass the guard" guard_mass_delete_staged
GIT_SAFE_COMMIT_SCOPED_FILES="file1.txt" GIT_SAFE_COMMIT_SCOPED_DELETIONS="file1.txt" \
    assert_fail "incomplete declaration cannot hide other deletions" guard_mass_delete_staged

# Test 15: the private index is the source of truth, not declarations
index="$TMPDIR/private index"
GIT_INDEX_FILE="$index" git read-tree HEAD
shared_before=$(git write-tree)
echo "Test 15: Scoped commits inspect their actual private index"
GIT_INDEX_FILE="$index" assert_pass "empty private index ignores 60 shared deletions" guard_mass_delete_staged
GIT_INDEX_FILE="$index" git update-index --force-remove file1.txt
GIT_INDEX_FILE="$index" assert_pass "one private deletion passes" guard_mass_delete_staged
for i in $(seq 2 60); do
    GIT_INDEX_FILE="$index" git update-index --force-remove "file$i.txt"
done
GIT_INDEX_FILE="$index" GIT_SAFE_COMMIT_SCOPED_FILES="" GIT_SAFE_COMMIT_SCOPED_DELETIONS="" \
    assert_fail "60 actual private deletions are blocked despite empty declarations" guard_mass_delete_staged
# shellcheck disable=SC1090
(source "$GUARD_SCRIPT"; GIT_INDEX_FILE="$index" guard_mass_delete_staged) 2> "$TMPDIR/diagnostic" || true
if grep -Fq 'GIT_INDEX_FILE=' "$TMPDIR/diagnostic" && \
    ! grep -Fq 'git restore --staged' "$TMPDIR/diagnostic"; then
    PASS=$((PASS + 1)); echo "  ✓ private-index recovery does not unstage shared paths"
else
    FAIL=$((FAIL + 1)); echo "  ✗ private-index recovery targets the wrong index"
fi
if [ "$(git write-tree)" = "$shared_before" ]; then
    PASS=$((PASS + 1)); echo "  ✓ shared index is unchanged"
else
    FAIL=$((FAIL + 1)); echo "  ✗ shared index changed"
fi

# Test 16: private-index phantom paths retain literal newlines
setup_repo
name=$'line\nname'
printf 'special path\n' > "$name"
git add . && git commit -q -m "newline path"
GIT_INDEX_FILE="$index" git read-tree HEAD
GIT_INDEX_FILE="$index" git update-index --force-remove "$name"
echo "Test 16: Private-index phantom detection preserves newlines"
GIT_INDEX_FILE="$index" GIT_SAFE_COMMIT_SCOPED_FILES="$name" GIT_SAFE_COMMIT_SCOPED_DELETIONS="$name" \
    PHANTOM_DELETE_THRESHOLD=0 ALLOW_MASS_DELETE=1 \
    assert_fail "newline phantom cannot escape the phantom limit" guard_mass_delete_staged
GIT_INDEX_FILE="$index" GIT_SAFE_COMMIT_SCOPED_FILES="$name" GIT_SAFE_COMMIT_SCOPED_DELETIONS="$name" \
    MASS_DELETE_THRESHOLD=0 ALLOW_UNTRACK=1 \
    assert_pass "approved newline untrack is not counted as real deletions" guard_mass_delete_staged
# shellcheck disable=SC1090
(source "$GUARD_SCRIPT"; GIT_INDEX_FILE="$index" PHANTOM_DELETE_THRESHOLD=0 guard_mass_delete_staged) 2> "$TMPDIR/diagnostic" || true
if grep -Fq 'GIT_INDEX_FILE=' "$TMPDIR/diagnostic" && \
    ! grep -Fq 'git restore --staged' "$TMPDIR/diagnostic"; then
    PASS=$((PASS + 1)); echo "  ✓ phantom recovery does not unstage shared paths"
else
    FAIL=$((FAIL + 1)); echo "  ✗ phantom recovery targets the wrong index"
fi

echo ""
echo "=== Results ==="
echo "  Passed: $PASS"
echo "  Failed: $FAIL"
echo ""

if [ "$FAIL" -gt 0 ]; then
    echo "FAILED"
    exit 1
else
    echo "ALL PASSED"
    exit 0
fi
