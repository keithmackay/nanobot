"""ChromaDB semantic memory client for nanobot."""
from __future__ import annotations

import asyncio
import json
import time
import urllib.request
from pathlib import Path
from typing import Any

from loguru import logger


LOCAL_OLLAMA_URL = "http://127.0.0.1:11434"
_WARN_INTERVAL_S = 300.0  # rate-limit repeated embed-failure warnings


class ChromaMemClient:
    """Semantic memory retrieval via local ChromaDB + Ollama embeddings.

    Embeddings are requested from ``ollama_url`` first; if that fails, the local
    Ollama (127.0.0.1:11434) is tried with the same model. Failures are logged
    at WARNING (rate-limited) rather than silently swallowed.

    NOTE: stored vectors must come from a compatible nomic-embed-text build. As
    of 2026-12 the local Ollama (0.15.x) reproduces stored vectors exactly
    (cosine 1.0000) while a newer remote Ollama (0.40.x) drifts to ~0.94 on
    longer text, so the local host is the safe default primary.

    Gracefully degrades to no-op if:
    - chromadb is not installed
    - every Ollama endpoint is unreachable (timeout / connection refused)
    - The collection doesn't exist yet
    """

    def __init__(
        self,
        ollama_url: str = LOCAL_OLLAMA_URL,
        chroma_data_dir: str = "~/.claude-mem/vector-db",
        project: str = "nanobot",
        top_k: int = 5,
        model: str = "nomic-embed-text",
    ) -> None:
        self.ollama_url = ollama_url.rstrip("/")
        # Ordered endpoints: configured URL first, local Ollama as backup.
        self.embed_urls: list[str] = [self.ollama_url]
        if LOCAL_OLLAMA_URL not in self.embed_urls:
            self.embed_urls.append(LOCAL_OLLAMA_URL)
        self._last_warn: dict[str, float] = {}
        self.chroma_data_dir = str(Path(chroma_data_dir).expanduser())
        self.project = project
        self.top_k = top_k
        self.model = model
        self._collection: Any = None
        self._chroma_unavailable: bool = False  # set True on first chromadb import failure

    def _get_collection(self) -> Any | None:
        """Lazily load ChromaDB collection. Returns None if unavailable."""
        if self._collection is not None:
            return self._collection
        if self._chroma_unavailable:
            return None
        try:
            import chromadb  # noqa: PLC0415
            client = chromadb.PersistentClient(path=self.chroma_data_dir)
            col_name = f"cm__{self.project}"
            self._collection = client.get_collection(col_name)
            logger.debug("ChromaMemClient: loaded collection {}", col_name)
            return self._collection
        except ImportError:
            self._chroma_unavailable = True
            logger.warning("chromadb not installed — semantic memory disabled")
            return None
        except Exception as e:
            logger.debug("ChromaMemClient: collection unavailable: {}", e)
            return None

    def _warn_once(self, key: str, msg: str, *args: Any) -> None:
        """Log a WARNING at most once per _WARN_INTERVAL_S per key."""
        now = time.monotonic()
        if now - self._last_warn.get(key, -_WARN_INTERVAL_S) >= _WARN_INTERVAL_S:
            self._last_warn[key] = now
            logger.warning(msg, *args)

    def _embed_one(self, url: str, text: str) -> list[float]:
        payload = json.dumps({"model": self.model, "input": [text[:2000]]}).encode()
        req = urllib.request.Request(
            f"{url}/api/embed",
            data=payload,
            headers={"Content-Type": "application/json"},
        )
        # Local Ollama runs niced on a small CPU and may need a cold model load.
        timeout = 20 if url == LOCAL_OLLAMA_URL else 5
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read())["embeddings"][0]

    def _embed_sync(self, text: str) -> list[float] | None:
        """Embed text via Ollama, trying each endpoint in order.

        Returns None only if every endpoint fails.
        """
        errors: list[str] = []
        for i, url in enumerate(self.embed_urls):
            try:
                vec = self._embed_one(url, text)
            except Exception as e:
                errors.append(f"{url}: {e}")
                continue
            if i > 0:
                self._warn_once(
                    "fallback",
                    "ChromaMemClient: embedding via fallback {} ({} failed)",
                    url, "; ".join(errors),
                )
            return vec
        self._warn_once(
            "all_failed",
            "ChromaMemClient: all embedding endpoints failed, semantic memory disabled "
            "for this query: {}", "; ".join(errors),
        )
        return None

    async def search(
        self,
        query: str,
        top_k: int | None = None,
        max_distance: float | None = None,
    ) -> tuple[str | None, float]:
        """Search ChromaDB for semantically similar past content.

        Args:
            query: The search query text.
            top_k: Max results to return. Defaults to self.top_k.
            max_distance: Only include results with ChromaDB distance ≤ this value.
                Distance is squared L2; ~0.3 = very similar, ~0.6 = loosely related,
                >0.8 = probably irrelevant. None = no threshold (return all top_k).

        Returns:
            (result_text, best_distance) where best_distance is the lowest distance
            seen across ALL queried results (before max_distance filtering), so the
            caller can decide whether to fall back to MemPalace. Returns float('inf')
            if the collection is empty or unavailable.
        """
        col = self._get_collection()
        if col is None:
            return (None, float("inf"))

        embedding = await asyncio.to_thread(self._embed_sync, query)
        if embedding is None:
            return (None, float("inf"))

        k = top_k if top_k is not None else self.top_k

        try:
            count = col.count()
            if count == 0:
                return (None, float("inf"))
            n = min(k, count)

            def _query() -> Any:
                return col.query(
                    query_embeddings=[embedding],
                    n_results=n,
                    include=["documents", "metadatas", "distances"],
                )

            results = await asyncio.to_thread(_query)
        except Exception as e:
            logger.debug("ChromaMemClient: query failed: {}", e)
            return (None, float("inf"))

        docs = results.get("documents", [[]])[0]
        metas = results.get("metadatas", [[]])[0]
        distances = results.get("distances", [[]])[0]

        if not docs:
            return (None, float("inf"))

        # best_distance tracks the closest match seen BEFORE threshold filtering,
        # so the caller can decide whether to fall back to MemPalace.
        best_distance = min(distances) if distances else float("inf")

        _TYPE_LABELS = {
            "user_prompt": "You asked",
            "assistant_response": "I said",
            "observation": "Noted",
            "session_summary": "Session summary",
        }

        lines = []
        for doc, meta, dist in zip(docs, metas, distances):
            if max_distance is not None and dist > max_distance:
                continue
            doc_type = (meta or {}).get("doc_type", "")
            label = _TYPE_LABELS.get(doc_type, "Past context")
            snippet = doc[:300].replace("\n", " ").strip()
            lines.append(f"- [{label}] {snippet}")

        if not lines:
            return (None, best_distance)

        return ("# Relevant Past Context\n\n" + "\n".join(lines), best_distance)

    async def get_vault_context(
        self,
        seed_query: str,
        n_results: int = 15,
    ) -> str | None:
        """Fetch KeithVault notes semantically relevant to a personality's domain.

        Uses the seed_query to rank vault notes by relevance. Filters to only
        vault notes (source == keithvault) so conversation history is excluded.
        Returns a formatted block for injection into the system prompt.
        """
        col = self._get_collection()
        if col is None:
            return None

        embedding = await asyncio.to_thread(self._embed_sync, seed_query)
        if embedding is None:
            return None

        try:
            count = col.count()
            if count == 0:
                return None
            n = min(n_results, count)

            def _query() -> Any:
                return col.query(
                    query_embeddings=[embedding],
                    n_results=n,
                    include=["documents", "metadatas"],
                    where={"source": {"$eq": "keithvault"}},
                )

            results = await asyncio.to_thread(_query)
        except Exception as e:
            logger.debug("ChromaMemClient: vault context query failed: {}", e)
            return None

        docs = results.get("documents", [[]])[0]
        metas = results.get("metadatas", [[]])[0]

        if not docs:
            return None

        lines = []
        for doc, meta in zip(docs, metas):
            title = (meta or {}).get("title", "Note")
            context = (meta or {}).get("context", "")
            note_type = (meta or {}).get("type", "")
            # Doc text starts with "[KeithVault: title]\ncontext: ...\ntags: ...\n{body}"
            # Skip the header lines to get the actual body for the snippet
            body_lines = doc.split("\n")
            body_start = next(
                (i for i, l in enumerate(body_lines) if not l.startswith("[KeithVault") and not l.startswith("context:") and not l.startswith("tags:") and l.strip()),
                0,
            )
            snippet = " ".join(body_lines[body_start:])[:400].strip()
            lines.append(f"**{title}** ({context} / {note_type}): {snippet}")

        return "# Vault Context — Your Knowledge Base\n\n" + "\n\n".join(lines)
