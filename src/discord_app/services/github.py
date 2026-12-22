"""Creates GitHub issues, with images kept on a branch of their own.

GitHub's API can't attach images to an issue, so they are committed to a separate branch
and shown from there. That branch shares no history with the code.
"""
import base64

import httpx

IMAGE_BRANCH = "feedback-images"


class GitHubClient:
    def __init__(self, token: str, repo: str):
        self.repo = repo
        self._client = httpx.AsyncClient(
            base_url=f"https://api.github.com/repos/{repo}",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
            timeout=30.0,
        )

    async def _send(self, method: str, path: str, body: dict | None = None) -> dict:
        r = await self._client.request(method, path, json=body)
        r.raise_for_status()
        return r.json()

    async def create_issue(self, title: str, body: str, labels: list[str]) -> dict:
        return await self._send("POST", "/issues", {"title": title, "body": body, "labels": labels})

    async def _ensure_image_branch(self):
        r = await self._client.get(f"/git/ref/heads/{IMAGE_BRANCH}")
        if r.status_code != 404:
            r.raise_for_status()
            return
        readme = {"path": "README.md", "mode": "100644", "type": "blob", "content": "Images sent with /feedback.\n"}
        tree = await self._send("POST", "/git/trees", {"tree": [readme]})
        commit = await self._send(
            "POST", "/git/commits", {"message": "Start the feedback images branch", "tree": tree["sha"], "parents": []}
        )
        await self._send("POST", "/git/refs", {"ref": f"refs/heads/{IMAGE_BRANCH}", "sha": commit["sha"]})

    async def upload_image(self, name: str, data: bytes) -> str:
        """Store an image and return a link that works inside an issue."""
        await self._ensure_image_branch()
        await self._send("PUT", f"/contents/{name}", {
            "message": f"Add {name}", "content": base64.b64encode(data).decode(), "branch": IMAGE_BRANCH,
        })
        return f"https://github.com/{self.repo}/blob/{IMAGE_BRANCH}/{name}?raw=true"

    async def close(self):
        await self._client.aclose()
