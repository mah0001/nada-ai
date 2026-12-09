"""Embedding behavior without loading large models."""

import os
from unittest.mock import MagicMock, patch

import numpy as np

from nada_ai.search.backend.opensearch.embeddings import (
    EmbeddingService,
    _cap_native_thread_pools,
    _load_model,
    plan_batches,
)
from nada_ai.settings import Settings


def test_describe_query_encoding_literal_overrides_name():
    s = Settings()
    s.query_prompt = "Instruct: x\nQuery: "
    s.query_prompt_name = "web_search_query"
    assert s.describe_query_encoding() == {
        "active": "literal_prompt",
        "prompt": "Instruct: x\nQuery: ",
        "prompt_name_configured": "web_search_query",
    }


def test_describe_query_encoding_prompt_name():
    s = Settings()
    s.query_prompt = None
    s.query_prompt_name = "web_search_query"
    assert s.describe_query_encoding() == {"active": "prompt_name", "prompt_name": "web_search_query"}


def test_describe_query_encoding_symmetric():
    s = Settings()
    s.query_prompt = None
    s.query_prompt_name = None
    assert s.describe_query_encoding() == {"active": "symmetric"}


def test_encode_query_uses_prompt_when_set():
    _load_model.cache_clear()
    settings = Settings()
    settings.query_prompt = None
    settings.query_prompt_name = "web_search_query"
    mock_model = MagicMock()
    mock_model.encode.return_value = np.array([[1.0, 0.0, 0.0]])
    mock_model.get_sentence_embedding_dimension.return_value = 3

    with patch("nada_ai.search.backend.opensearch.embeddings._load_model", return_value=mock_model):
        svc = EmbeddingService(settings)
        svc.encode_query("hello")

    mock_model.encode.assert_called()
    assert mock_model.encode.call_args.kwargs.get("prompt_name") == "web_search_query"


def test_encode_query_symmetric_when_prompt_none():
    _load_model.cache_clear()
    settings = Settings()
    settings.query_prompt = None
    settings.query_prompt_name = None
    mock_model = MagicMock()
    mock_model.encode.return_value = np.array([[0.0, 1.0, 0.0]])
    mock_model.get_sentence_embedding_dimension.return_value = 3

    with patch("nada_ai.search.backend.opensearch.embeddings._load_model", return_value=mock_model):
        svc = EmbeddingService(settings)
        svc.encode_query("hello")

    assert "prompt_name" not in mock_model.encode.call_args.kwargs


def test_encode_query_literal_prompt_overrides_prompt_name():
    _load_model.cache_clear()
    settings = Settings()
    settings.query_prompt = "Instruct: test\nQuery: "
    settings.query_prompt_name = "web_search_query"
    mock_model = MagicMock()
    mock_model.encode.return_value = np.array([[0.0, 0.0, 1.0]])
    mock_model.get_sentence_embedding_dimension.return_value = 3

    with patch("nada_ai.search.backend.opensearch.embeddings._load_model", return_value=mock_model):
        svc = EmbeddingService(settings)
        svc.encode_query("hello")

    assert mock_model.encode.call_args.kwargs.get("prompt") == "Instruct: test\nQuery: "
    assert "prompt_name" not in mock_model.encode.call_args.kwargs


def test_encode_query_request_override_prompt_name():
    _load_model.cache_clear()
    settings = Settings()
    settings.query_prompt = "Instruct: server\nQuery: "
    settings.query_prompt_name = None
    mock_model = MagicMock()
    mock_model.encode.return_value = np.array([[1.0, 0.0, 0.0]])
    mock_model.get_sentence_embedding_dimension.return_value = 3

    with patch("nada_ai.search.backend.opensearch.embeddings._load_model", return_value=mock_model):
        svc = EmbeddingService(settings)
        svc.encode_query("hello", query_prompt_name="web_search_query")

    assert mock_model.encode.call_args.kwargs.get("prompt_name") == "web_search_query"
    assert "prompt" not in mock_model.encode.call_args.kwargs


def test_cap_native_thread_pools_sets_all_expected_vars(monkeypatch):
    for var in ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS", "TOKENIZERS_PARALLELISM"):
        monkeypatch.delenv(var, raising=False)

    _cap_native_thread_pools(4)

    assert os.environ["OMP_NUM_THREADS"] == "4"
    assert os.environ["MKL_NUM_THREADS"] == "4"
    assert os.environ["OPENBLAS_NUM_THREADS"] == "4"
    assert os.environ["TOKENIZERS_PARALLELISM"] == "false"


def test_cap_native_thread_pools_respects_operators_own_setting(monkeypatch):
    """An operator's own explicit env var (set independently of
    NADA_EMBEDDING_NUM_THREADS in their deployment) must win — this only
    fills in a default, never overrides."""
    monkeypatch.setenv("OMP_NUM_THREADS", "8")
    monkeypatch.delenv("TOKENIZERS_PARALLELISM", raising=False)

    _cap_native_thread_pools(4)

    assert os.environ["OMP_NUM_THREADS"] == "8"
    assert os.environ["TOKENIZERS_PARALLELISM"] == "false"


def test_encode_query_request_override_literal_prompt():
    _load_model.cache_clear()
    settings = Settings()
    settings.query_prompt = None
    settings.query_prompt_name = "web_search_query"
    mock_model = MagicMock()
    mock_model.encode.return_value = np.array([[0.0, 1.0, 0.0]])
    mock_model.get_sentence_embedding_dimension.return_value = 3

    with patch("nada_ai.search.backend.opensearch.embeddings._load_model", return_value=mock_model):
        svc = EmbeddingService(settings)
        svc.encode_query("hello", query_prompt="Custom:\n")

    assert mock_model.encode.call_args.kwargs.get("prompt") == "Custom:\n"
    assert "prompt_name" not in mock_model.encode.call_args.kwargs


def _model_with_limit(limit):
    model = MagicMock()
    model.max_seq_length = limit
    return model


def test_load_model_caps_max_seq_length():
    """A model that takes tens of thousands of tokens is capped at embedding_max_seq_length."""
    _load_model.cache_clear()
    model = _model_with_limit(32768)
    with patch("sentence_transformers.SentenceTransformer", return_value=model):
        assert _load_model("m-cap", (), None, None, 512) is model
    assert model.max_seq_length == 512


def test_load_model_keeps_lower_model_limit():
    _load_model.cache_clear()
    model = _model_with_limit(256)
    with patch("sentence_transformers.SentenceTransformer", return_value=model):
        _load_model("m-low", (), None, None, 512)
    assert model.max_seq_length == 256


def test_load_model_caps_unlimited_model():
    _load_model.cache_clear()
    model = _model_with_limit(None)
    with patch("sentence_transformers.SentenceTransformer", return_value=model):
        _load_model("m-none", (), None, None, 512)
    assert model.max_seq_length == 512


def test_embedding_service_passes_max_seq_length():
    _load_model.cache_clear()
    settings = Settings()
    settings.embedding_max_seq_length = 1024
    with patch("nada_ai.search.backend.opensearch.embeddings._load_model", return_value=MagicMock()) as load:
        EmbeddingService(settings)
    assert load.call_args.args[-1] == 1024


# -- batches bounded by tokens


def _padded_tokens(batch, lengths):
    return len(batch) * max(lengths[i] for i in batch)


def test_batches_never_exceed_the_token_budget_or_the_text_count():
    lengths = [700, 3000, 120, 1024, 950, 60, 2400, 512, 800, 30] * 7
    batches = plan_batches(lengths, max_texts=8, max_tokens=4096)
    assert sorted(i for b in batches for i in b) == list(range(len(lengths)))  # every text, once
    for batch in batches:
        assert len(batch) <= 8
        assert len(batch) == 1 or _padded_tokens(batch, lengths) <= 4096


def test_a_text_longer_than_the_budget_is_embedded_alone():
    batches = plan_batches([100, 9000, 100], max_texts=32, max_tokens=4096)
    assert [1] in batches
    assert sorted(len(b) for b in batches) == [1, 2]


def test_batches_take_the_longest_texts_first_so_short_ones_are_not_padded_to_them():
    lengths = [50, 2000, 60, 1900, 40]
    batches = plan_batches(lengths, max_texts=32, max_tokens=4000)
    assert batches == [[1, 3], [2, 0, 4]]  # 2 x 2000, then 3 x 60


def _service_with_fake_model(lengths_by_text, *, max_texts=2, max_tokens=4096):
    """An EmbeddingService over a fake model: each text's vector is [its index in a lookup, 0]."""
    settings = Settings()
    settings.embedding_batch_size = max_texts
    settings.embedding_max_batch_tokens = max_tokens
    model = MagicMock()
    model.max_seq_length = 8192
    model.tokenizer.side_effect = lambda texts, **_: {"input_ids": [[0] * lengths_by_text[t] for t in texts]}
    keys = list(lengths_by_text)
    model.encode.side_effect = lambda texts, **_: np.array([[float(keys.index(t)), 0.0] for t in texts])
    with patch("nada_ai.search.backend.opensearch.embeddings._load_model", return_value=model):
        return EmbeddingService(settings), model


def test_encode_corpus_returns_the_vectors_in_input_order():
    lengths = {"a": 10, "b": 3000, "c": 500, "d": 20, "e": 2500}
    svc, model = _service_with_fake_model(lengths)
    texts = ["a", "b", "c", "d", "e"]
    vectors = svc.encode_corpus(texts)
    assert [int(v[0]) for v in vectors] == [0, 1, 2, 3, 4]
    # sorted by length and packed: b alone (2 x 3000 > 4096), e alone, then c and d, then a
    assert [c.args[0] for c in model.encode.call_args_list] == [["b"], ["e"], ["c", "d"], ["a"]]
    assert all(c.kwargs["batch_size"] == len(c.args[0]) for c in model.encode.call_args_list)


def test_token_lengths_are_read_at_the_input_cap():
    svc, model = _service_with_fake_model({"x": 5})
    assert svc.token_lengths(["x"]) == [5]
    assert model.tokenizer.call_args.kwargs["max_length"] == svc.input_cap
    assert model.tokenizer.call_args.kwargs["truncation"] is True


def test_the_default_cap_and_batch_budget():
    settings = Settings()
    assert settings.embedding_max_seq_length == 8192
    assert settings.embedding_max_batch_tokens == 16_384
