"""eBay Taxonomy API: category suggestions for EBAY_GB, cached on disk."""
import json

import httpx

from app import paths
from app.platforms.ebay.auth import EbayAuth


class CategoryService:
    def __init__(self, auth: EbayAuth, transport: httpx.BaseTransport | None = None):
        self.auth = auth
        self.api_base = auth.urls["api_base"]
        self._client = httpx.Client(transport=transport, timeout=30)

    @property
    def _cache_path(self):
        return paths.data_dir() / "ebay_taxonomy_cache.json"

    def _load_cache(self) -> dict:
        if self._cache_path.exists():
            try:
                return json.loads(self._cache_path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                pass
        return {}

    def _save_cache(self, cache: dict) -> None:
        paths.data_dir().mkdir(parents=True, exist_ok=True)
        self._cache_path.write_text(json.dumps(cache, indent=2), encoding="utf-8")

    def _get(self, path: str) -> dict:
        resp = self._client.get(
            f"{self.api_base}{path}",
            headers={"Authorization": f"Bearer {self.auth.app_token()}"},
        )
        resp.raise_for_status()
        return resp.json()

    def default_tree_id(self) -> str:
        cache = self._load_cache()
        if "tree_id" not in cache:
            data = self._get(
                "/commerce/taxonomy/v1/get_default_category_tree_id?marketplace_id=EBAY_GB"
            )
            cache["tree_id"] = data["categoryTreeId"]
            self._save_cache(cache)
        return cache["tree_id"]

    def suggest(self, query: str) -> list[dict]:
        """Top category suggestions for a title/query: [{id, name, path}]."""
        query = query.strip()
        if not query:
            return []
        cache = self._load_cache()
        suggestions = cache.setdefault("suggestions", {})
        if query in suggestions:
            return suggestions[query]

        tree_id = self.default_tree_id()
        data = self._get(
            f"/commerce/taxonomy/v1/category_tree/{tree_id}/get_category_suggestions"
            f"?q={httpx.QueryParams({'q': query})['q']}"
        )
        results = []
        for node in data.get("categorySuggestions", [])[:8]:
            cat = node.get("category", {})
            ancestors = node.get("categoryTreeNodeAncestors", [])
            path = " > ".join(
                a.get("categoryName", "") for a in reversed(ancestors)
            )
            results.append({
                "id": cat.get("categoryId", ""),
                "name": cat.get("categoryName", ""),
                "path": f"{path} > {cat.get('categoryName', '')}" if path else cat.get("categoryName", ""),
            })
        suggestions[query] = results
        self._save_cache(cache)
        return results
