from __future__ import annotations

import os
from functools import lru_cache
from typing import Any

import numpy as np

from nada_ai.search.backend.opensearch.search_cache import LruCache
from nada_ai.settings import Settings


def _cap_native_thread_pools(num_threads: int) -> None:
    """Cap every thread pool involved in local embedding inference, not just PyTorch's.

    ``torch.set_num_threads`` only controls PyTorch's own ATen/intra-op thread
    pool. The OpenMP/MKL/OpenBLAS backend underneath it and the HuggingFace
    ``tokenizers`` library (Rust, via Rayon) each keep their own independent
    thread pool that defaults to every visible CPU core regardless of that
    call — confirmed live: with only ``torch.set_num_threads`` capped, a
    4-thread budget still measured 700-1000%+ CPU during a real reindex,
    because these two were still using every core underneath it.

    Must run before the first import of ``sentence_transformers``/``torch`` in
    this process: these are native libraries read at load/first-use time, not
    something a later Python-level call can retroactively constrain.
    ``setdefault`` so an operator's own explicit env var (set in their
    deployment, decoupled from ``NADA_EMBEDDING_NUM_THREADS``) still wins.
    """
    n = str(num_threads)
    for var in ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS"):
        os.environ.setdefault(var, n)
    os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")


@lru_cache(maxsize=8)
def _load_model(
    model_id: str,
    model_kwargs_tuple: tuple[tuple[str, str], ...],
    device: str | None,
    num_threads: int | None,
    max_seq_length: int,
) -> Any:
    if num_threads is not None:
        _cap_native_thread_pools(num_threads)

    try:
        from sentence_transformers import SentenceTransformer
    except ImportError as e:
        raise ImportError(
            "sentence-transformers is required for embedding_backend=local. "
            "Install: uv sync --extra local (or pip install 'nada-ai[local]')."
        ) from e

    if num_threads is not None:
        # Also set torch's own thread count explicitly: even though the env
        # vars above are the ones that actually stopped the 700%+ CPU usage,
        # torch.set_num_threads still matters for its ATen/interop pool and
        # for a torch that was already imported elsewhere in this process
        # before this function ran (env vars set here would be too late for
        # a thread pool that already initialized).
        import torch

        torch.set_num_threads(num_threads)

    kwargs = dict(model_kwargs_tuple)
    if kwargs:
        model = SentenceTransformer(model_id, device=device, model_kwargs=kwargs)
    else:
        model = SentenceTransformer(model_id, device=device)
    _cap_max_seq_length(model, max_seq_length)
    return model


def _cap_max_seq_length(model: Any, max_seq_length: int) -> None:
    """Embed at most ``max_seq_length`` tokens of a text (``embedding_max_seq_length``); a model's own lower limit
    stays. Without a cap a model takes as many tokens as it supports, and a batch is padded to its longest text."""
    own = model.max_seq_length
    if own is None or own > max_seq_length:
        model.max_seq_length = max_seq_length


def plan_batches(lengths: list[int], *, max_texts: int, max_tokens: int) -> list[list[int]]:
    """Group text indexes into encode batches, longest texts first: each batch holds at most ``max_texts`` texts and,
    padded to its longest text, at most ``max_tokens`` tokens. A text longer than ``max_tokens`` is a batch of its own.
    """
    order = sorted(range(len(lengths)), key=lambda i: (-lengths[i], i))
    batches: list[list[int]] = []
    batch: list[int] = []
    for i in order:
        # longest first: the batch's padded length is its first text's
        longest = lengths[batch[0]] if batch else lengths[i]
        if batch and (len(batch) >= max_texts or (len(batch) + 1) * longest > max_tokens):
            batches.append(batch)
            batch = []
        batch.append(i)
    if batch:
        batches.append(batch)
    return batches


class EmbeddingService:
    """SentenceTransformer wrapper with optional asymmetric query encoding."""

    def __init__(self, settings: Settings):
        self._settings = settings
        t = tuple(sorted((self._settings.embedding_model_kwargs or {}).items()))
        self._model = _load_model(
            self._settings.embedding_model_id,
            t,
            self._settings.embedding_device,
            self._settings.embedding_num_threads,
            self._settings.embedding_max_seq_length,
        )
        #: Query vectors by (prompt, prompt name, text); see ``search_cache``.
        self._query_vectors: LruCache[np.ndarray] = LruCache(self._settings.embedding_query_cache_size)

    @property
    def model(self) -> Any:
        return self._model

    @property
    def input_cap(self) -> int:
        """Longest input, in tokens, this model embeds: ``embedding_max_seq_length``, or the model's own lower limit."""
        return int(self._model.max_seq_length)

    def embedding_dimension(self) -> int:
        # sentence-transformers 5+ prefers get_embedding_dimension; older models use get_sentence_embedding_dimension.
        get_dim = getattr(self._model, "get_embedding_dimension", None)
        if callable(get_dim):
            try:
                return int(get_dim())
            except (TypeError, ValueError):
                pass
        return int(self._model.get_sentence_embedding_dimension())

    def token_lengths(self, texts: list[str]) -> list[int]:
        """How many tokens of each text the model reads: its length with the model's special tokens, at most the
        input cap (the part past the cap is never read, so it takes no memory)."""
        encoded = self._model.tokenizer(
            texts, add_special_tokens=True, truncation=True, max_length=self.input_cap, verbose=False
        )["input_ids"]
        return [len(ids) for ids in encoded]

    def encode_corpus(self, texts: list[str], show_progress_bar: bool = False) -> np.ndarray:
        """One normalized vector per text, in the order of ``texts``, in batches bounded by tokens.

        A batch is padded to its longest text, so the memory it takes grows with *texts x longest text*, not with the
        number of texts (on CPU, harrier-270m: about 56 KB per padded token). Texts are sorted longest first and packed
        into batches of at most ``embedding_batch_size`` texts and at most ``embedding_max_batch_tokens`` padded
        tokens; a text longer than that budget is embedded alone. One long text then costs its own length, never the
        whole batch at that length, so the input cap can cover long texts. Sorting also means short texts are no
        longer padded to a long neighbour's length.
        """
        if not texts:
            return np.array([])
        batches = plan_batches(
            self.token_lengths(texts),
            max_texts=self._settings.embedding_batch_size,
            max_tokens=self._settings.embedding_max_batch_tokens,
        )
        if show_progress_bar:
            from tqdm.auto import tqdm

            batches = tqdm(batches, unit="batch", desc="Embed", leave=False)
        vectors: list[np.ndarray | None] = [None] * len(texts)
        for batch in batches:
            encoded = self._model.encode(
                [texts[i] for i in batch],
                batch_size=len(batch),
                normalize_embeddings=True,
                show_progress_bar=False,
            )
            for i, vector in zip(batch, encoded, strict=True):
                vectors[i] = vector
        return np.stack(vectors)

    def encode_query(
        self,
        text: str,
        show_progress_bar: bool = False,
        *,
        query_prompt: str | None = None,
        query_prompt_name: str | None = None,
    ) -> np.ndarray:
        """Encode a search query; optional overrides apply instead of server settings when set.

        The vector is kept in memory (``embedding_query_cache_size``), so the same query on the next page or another
        tab is not embedded again. A copy is returned: a caller may change it.
        """
        if query_prompt is not None:
            lit, name = query_prompt, None
        elif query_prompt_name is not None:
            lit, name = None, query_prompt_name
        else:
            lit, name = self._settings.query_prompt, self._settings.query_prompt_name
        key = (lit, name, text)
        cached = self._query_vectors.get(key)
        if cached is not None:
            return cached[0].copy()
        vector = self._encode_query(text, lit, name, show_progress_bar)
        self._query_vectors.put(key, vector.copy())
        return vector

    def _encode_query(self, text: str, lit: str | None, name: str | None, show_progress_bar: bool) -> np.ndarray:
        common = {
            "batch_size": 1,
            "normalize_embeddings": True,
            "show_progress_bar": show_progress_bar,
        }
        if lit:
            return self._model.encode([text], prompt=lit, **common)[0]
        if name:
            return self._model.encode([text], prompt_name=name, **common)[0]
        return self._model.encode([text], **common)[0]
