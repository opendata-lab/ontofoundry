"""Delete one workspace and everything under it from the platform database.

Demo preparation script; delegates the actual deletion to the shared workspace
service so the FK deletion order stays in one place.

    cd apps/api && uv run --python 3.13 python \
        ../../docs/demo/coffee-channel-sales/scripts/purge_workspace.py <slug>
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from ontofoundry_api.db_models import WorkspaceRecord
from ontofoundry_api.services.workspaces import delete_workspace


def purge(url: str, slug: str, data_dir: Path | None = None) -> None:
    engine = create_engine(url)
    with Session(engine) as session:
        workspace_id = session.scalar(select(WorkspaceRecord.id).where(WorkspaceRecord.slug == slug))
        if workspace_id is None:
            print("没有这个空间:", slug)
            return
        counts = delete_workspace(
            session,
            workspace_id,
            data_dir=data_dir,
            require_disabled=False,
        )
        for table_name, count in counts.items():
            if table_name != "workspaces":
                print(f"  {table_name}: {count}")
        print("已删除空间", slug)


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    raw_dir = os.environ.get("ONTOFOUNDRY_DATA_DIR")
    purge(
        os.environ["ONTOFOUNDRY_DATABASE_URL"],
        sys.argv[1],
        data_dir=Path(raw_dir) if raw_dir else None,
    )
