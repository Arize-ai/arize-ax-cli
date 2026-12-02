"""Local manifest that chains the post-train steps and makes them resumable."""

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ax.core.exceptions import UsageError

MANIFEST_NAME = "post-train.json"


def write_text_atomic(path: Path, text: str) -> None:
    """Write ``text`` so a crash leaves either the old file or the new one."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text)
    os.replace(tmp, path)


class Manifest:
    """A JSON file in the working directory recording every step's ids.

    Each step reads what the previous one wrote (dataset id, training job,
    model, deployment, experiment) so steps can run alone or via ``run``.
    """

    def __init__(self, directory: Path) -> None:
        """Bind the manifest to ``directory``."""
        self.directory = directory
        self.path = directory / MANIFEST_NAME
        self.data: dict[str, Any] = {}
        if self.path.exists():
            try:
                self.data = json.loads(self.path.read_text())
            except json.JSONDecodeError as e:
                raise UsageError(
                    f"{self.path} is not valid JSON ({e}); fix it or start "
                    "in a new --dir"
                ) from e

    def get(self, key: str, default: Any = None) -> Any:  # noqa: ANN401
        """Return a recorded value."""
        return self.data.get(key, default)

    def update(self, **values: Any) -> None:  # noqa: ANN401
        """Record values and write the file."""
        self.data.update(values)
        self.data["updated_at"] = datetime.now(timezone.utc).isoformat()
        self.directory.mkdir(parents=True, exist_ok=True)
        write_text_atomic(
            self.path, json.dumps(self.data, indent=2, default=str)
        )
