"""Unit tests for gptme_consortium plugin."""

from unittest.mock import patch

import pytest
from gptme.config import Config
from gptme.message import Message
from gptme_consortium.tools import consortium
from gptme_consortium.tools.consortium import (
    ConsortiumResult,
    _synthesize_consensus,
    query_consortium,
)


class TestQueryConsortium:
    """Tests for query_consortium function."""

    def test_query_consortium_basic(self):
        """Test basic consortium query with default models."""
        with (
            patch(
                "gptme_consortium.tools.consortium._query_single_model"
            ) as mock_query,
            patch(
                "gptme_consortium.tools.consortium._synthesize_consensus"
            ) as mock_synth,
        ):
            # Mock individual model responses (5 default models)
            mock_query.side_effect = [
                "Response from model 1",
                "Response from model 2",
                "Response from model 3",
                "Response from model 4",
                "Response from model 5",
            ]

            # Mock synthesis result
            mock_synth.return_value = {
                "consensus": "Test consensus",
                "confidence": 0.85,
                "reasoning": "Test reasoning",
            }

            result = query_consortium(question="Test question")

            assert isinstance(result, ConsortiumResult)
            assert result.question == "Test question"
            assert result.consensus == "Test consensus"
            # Confidence is now: base * success_rate * (0.5 + 0.5 * agreement)
            # With agreement_score calculated from responses
            assert 0.6 < result.confidence < 0.9  # Reasonable range
            assert result.synthesis_reasoning == "Test reasoning"
            assert len(result.models_used) == 5  # Default models (5 frontier models)
            assert result.arbiter_model == "anthropic/claude-sonnet-5-5"
            assert hasattr(result, "agreement_score")
            assert 0.0 <= result.agreement_score <= 1.0

    def test_default_arbiter_is_sent_to_gptme(self):
        """The default arbiter must reach gptme as a model that is still served."""
        with patch("gptme.llm.reply") as mock_reply:
            mock_reply.return_value.content = '{"consensus": "ok", "confidence": 1}'

            query_consortium(question="Test question", models=["openai/gpt-5.1"])

        assert mock_reply.call_args_list[-1].args[1] == "anthropic/claude-sonnet-5-5"

    def test_query_consortium_custom_models(self):
        """Test consortium query with custom model list."""
        custom_models = ["anthropic/claude-sonnet-4-5", "openai/gpt-5.1"]

        with (
            patch(
                "gptme_consortium.tools.consortium._query_single_model"
            ) as mock_query,
            patch(
                "gptme_consortium.tools.consortium._synthesize_consensus"
            ) as mock_synth,
        ):
            mock_query.side_effect = ["Response 1", "Response 2"]
            mock_synth.return_value = {
                "consensus": "Custom consensus",
                "confidence": 0.9,
                "reasoning": "Custom reasoning",
            }

            result = query_consortium(
                question="Test",
                models=custom_models,
            )

            assert len(result.models_used) == 2
            assert result.models_used == custom_models

    def test_query_consortium_custom_arbiter(self):
        """Test consortium query with custom arbiter model."""
        custom_arbiter = "openai/gpt-5.1"

        with (
            patch(
                "gptme_consortium.tools.consortium._query_single_model"
            ) as mock_query,
            patch(
                "gptme_consortium.tools.consortium._synthesize_consensus"
            ) as mock_synth,
        ):
            mock_query.return_value = "Response"
            mock_synth.return_value = {
                "consensus": "Test",
                "confidence": 0.8,
                "reasoning": "Test",
            }

            result = query_consortium(
                question="Test",
                arbiter=custom_arbiter,
            )

            assert result.arbiter_model == custom_arbiter

    def test_query_consortium_error_handling(self):
        """Test that individual model errors are captured."""
        with (
            patch(
                "gptme_consortium.tools.consortium._query_single_model"
            ) as mock_query,
            patch(
                "gptme_consortium.tools.consortium._synthesize_consensus"
            ) as mock_synth,
            patch("gptme_consortium.tools.consortium.time.sleep"),
        ):  # Mock sleep for faster tests
            # Account for retries: each error will be retried up to 3 times
            # Model 1: Success (1 call)
            # Model 2: Fail all retries (4 calls: initial + 3 retries)
            # Model 3: Success (1 call)
            # Model 4: Fail all retries (4 calls: initial + 3 retries)
            error = Exception("API Error")
            mock_query.side_effect = [
                "Success 1",  # Model 1
                error,
                error,
                error,
                error,  # Model 2: all attempts fail
                "Success 2",  # Model 3
                error,
                error,
                error,
                error,  # Model 4: all attempts fail
            ]

            mock_synth.return_value = {
                "consensus": "Partial consensus",
                "confidence": 0.6,
                "reasoning": "Based on available responses",
            }

            result = query_consortium(question="Test")

            # Should complete despite errors
            assert isinstance(result, ConsortiumResult)
            assert "Success 1" in str(result.responses.values())
            assert "Error: API Error" in str(result.responses.values())
            assert hasattr(result, "agreement_score")


class TestSynthesizeConsensus:
    """Tests for _synthesize_consensus function."""

    def test_synthesis_valid_json(self):
        """Test synthesis with valid JSON response."""
        responses = {
            "model1": "Response 1",
            "model2": "Response 2",
        }

        with patch(
            "gptme_consortium.tools.consortium._query_single_model"
        ) as mock_query:
            mock_query.return_value = '{"consensus": "Final answer", "confidence": 0.9, "reasoning": "Models agree"}'

            result = _synthesize_consensus(
                question="Test",
                responses=responses,
                arbiter="test-arbiter",
                threshold=0.8,
            )

            assert result["consensus"] == "Final answer"
            assert result["confidence"] == 0.9
            assert result["reasoning"] == "Models agree"

    def test_synthesis_invalid_json(self):
        """Test synthesis fallback for invalid JSON."""
        responses = {"model1": "Response"}

        with patch(
            "gptme_consortium.tools.consortium._query_single_model"
        ) as mock_query:
            mock_query.return_value = "This is not JSON"

            result = _synthesize_consensus(
                question="Test",
                responses=responses,
                arbiter="test-arbiter",
                threshold=0.8,
            )

            # Should fallback gracefully
            assert result["consensus"] == "This is not JSON"
            assert result["confidence"] == 0.5  # Default
            assert "Unable to parse" in result["reasoning"]

    def test_synthesis_missing_fields(self):
        """Test synthesis with incomplete JSON."""
        responses = {"model1": "Response"}

        with patch(
            "gptme_consortium.tools.consortium._query_single_model"
        ) as mock_query:
            mock_query.return_value = '{"consensus": "Answer only"}'

            result = _synthesize_consensus(
                question="Test",
                responses=responses,
                arbiter="test-arbiter",
                threshold=0.8,
            )

            # Should use defaults for missing fields
            assert result["consensus"] == "Answer only"
            assert result["confidence"] == 0.5  # Default
            assert result["reasoning"] == "No reasoning provided"  # Default

    @pytest.mark.parametrize(
        "raw_confidence",
        [
            "null",
            '"high"',
            '""',
            "true",
            "[]",
            "{}",
            '"nan"',
            '"inf"',
            "1" + "0" * 400,
            "-0.1",
            "-1",
            "1.1",
            "85",
        ],
    )
    def test_synthesis_invalid_confidence_falls_back_to_default(self, raw_confidence):
        """Test synthesis falls back to default confidence for null/non-numeric values."""
        responses = {"model1": "Response"}

        with patch(
            "gptme_consortium.tools.consortium._query_single_model"
        ) as mock_query:
            mock_query.return_value = (
                f'{{"consensus": "Answer", "confidence": {raw_confidence}, '
                f'"reasoning": "Reason"}}'
            )

            result = _synthesize_consensus(
                question="Test",
                responses=responses,
                arbiter="test-arbiter",
                threshold=0.8,
            )

            assert result["consensus"] == "Answer"
            assert result["confidence"] == 0.5
            assert result["reasoning"] == "Reason"

    def test_synthesis_zero_confidence_preserved(self):
        """Test that explicit 0.0 confidence is preserved and not replaced by default."""
        responses = {"model1": "Response"}

        with patch(
            "gptme_consortium.tools.consortium._query_single_model"
        ) as mock_query:
            mock_query.return_value = '{"consensus": "Answer", "confidence": 0.0, "reasoning": "No agreement"}'

            result = _synthesize_consensus(
                question="Test",
                responses=responses,
                arbiter="test-arbiter",
                threshold=0.8,
            )

            assert result["confidence"] == 0.0


class TestConsortiumResult:
    """Tests for ConsortiumResult dataclass."""

    def test_consortium_result_creation(self):
        """Test creating ConsortiumResult with all fields."""
        result = ConsortiumResult(
            question="Test question",
            consensus="Test consensus",
            confidence=0.85,
            responses={"model1": "Response 1"},
            synthesis_reasoning="Test reasoning",
            models_used=["model1"],
            arbiter_model="arbiter",
            agreement_score=0.9,
        )

        assert result.question == "Test question"
        assert result.consensus == "Test consensus"
        assert result.confidence == 0.85
        assert result.responses == {"model1": "Response 1"}
        assert result.agreement_score == 0.9
        assert result.synthesis_reasoning == "Test reasoning"
        assert result.models_used == ["model1"]
        assert result.arbiter_model == "arbiter"


@pytest.mark.slow
@pytest.mark.requires_api_keys
class TestConsortiumIntegration:
    """Integration tests requiring real API access."""

    def test_consortium_real_models(self):
        """Test with actual frontier models.

        Requires API keys for Anthropic, OpenAI, Google.
        """
        result = query_consortium(
            question="What is 2+2?",
            models=[
                "anthropic/claude-sonnet-5-5",
                "openai/gpt-5.1",
            ],
            confidence_threshold=0.7,
        )

        assert isinstance(result, ConsortiumResult)
        assert result.consensus  # Should have some answer
        assert result.confidence >= 0  # Should have confidence score
        assert len(result.responses) == 2
        assert result.models_used == ["anthropic/claude-sonnet-5-5", "openai/gpt-5.1"]

    @pytest.mark.slow
    def test_consensus_convergence(self):
        """Test that diverse models can reach consensus.

        Complex question to test synthesis capability.
        """
        result = query_consortium(
            question="Compare microservices vs monolith for a 3-person team",
            models=[
                "openai/gpt-4o",
                "openai/gpt-4o-mini",
            ],
            arbiter="openai/gpt-4o",
            confidence_threshold=0.4,  # Lower threshold to account for agreement scoring
        )

        assert isinstance(result, ConsortiumResult)
        assert result.confidence >= 0.4  # Adjusted for agreement-based confidence
        # Verify we got responses from all models
        assert (
            len([r for r in result.responses.values() if not r.startswith("Error:")])
            >= 2
        )
        assert len(result.synthesis_reasoning) > 100  # Substantive reasoning


def test_missing_api_key_is_not_retried_and_makes_no_consensus():
    """A key that is not set fails at once, and errors are never synthesized."""

    def no_key(*args, **kwargs):
        # The error gptme itself raises, so a changed message fails here.
        Config().get_env_required("CONSORTIUM_TEST_UNSET_API_KEY")

    with (
        patch("gptme.llm.reply", side_effect=no_key) as query,
        patch.object(consortium, "_synthesize_consensus") as synthesize,
    ):
        result = consortium.query_consortium(
            "q", models=["a/one", "b/two"], arbiter="a/one", query_delay=0
        )

    assert query.call_count == 2
    synthesize.assert_not_called()
    assert result.consensus.startswith("No model answered")
    assert "Failed to query b/two" in result.consensus
    assert result.confidence == 0.0
    assert result.agreement_score == 0.0


def test_key_error_from_a_malformed_response_is_retried():
    """Only a missing API key ends the retries, not every KeyError."""
    replies = [KeyError("choices"), Message("assistant", "answer")]

    with (
        patch("gptme.llm.reply", side_effect=replies) as query,
        patch.object(consortium.time, "sleep") as sleep,
    ):
        response = consortium._retry_with_backoff(
            lambda: consortium._query_single_model("a/one", "q")
        )

    assert response == "answer"
    assert query.call_count == 2
    sleep.assert_called_once()
