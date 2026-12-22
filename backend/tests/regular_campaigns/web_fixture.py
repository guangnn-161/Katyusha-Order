
"""Serve offline ACE and exercise US4 in a browser against the actual FastAPI routes."""
from contextlib import closing
from datetime import timedelta
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
from threading import Thread
import time


def run(root, dist, output, *, comparison=False, sources=False, directions=False, allocations=False, audit=False, release=False):
    import pytest
    import uvicorn
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from .offline_env import OfflineNetwork, configure

    standalone = output / "web-state"
    configure(standalone, root)
    runtime = standalone / "fixture-repo"
    shutil.copytree(dist, runtime / "frontend" / "dist")
    os.environ.update(ACE_REPO_ROOT=str(runtime), ACE_TELEGRAM_ENABLED="false", ACE_MEMETIC_ENABLED="false")
    with pytest.MonkeyPatch.context() as patch, closing(socket.socket()) as listener:
        guard = OfflineNetwork()
        guard.install(patch)
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        os.environ["ACE_PORT"] = str(port)
        from app.db.base import Base
        from app.main import app
        from app.regular_campaigns import events
        from app.regular_campaigns.models import Candidate, Event
        from .us3_fixture import Case, Clock
        from fastapi import Response
        from sqlalchemy import select

        engine = create_engine(f"sqlite:///{standalone / 'observed.db'}")
        Base.metadata.create_all(engine)
        sessions = sessionmaker(engine, expire_on_commit=False)
        if audit:
            from .us9_fixture import audit_case

            case, *_ = audit_case(sessions, standalone, Clock(), many=True)
        elif allocations:
            from .us8_fixture import execute_fixture

            _, case = execute_fixture(sessions, standalone, Clock(), return_case=True)
        elif comparison:
            from .us5_fixture import run_pilot, synthetic_case

            case = synthetic_case(sessions, standalone, Clock())
            run_pilot(case)
        elif sources:
            from .fake_transport import provider
            from .us6_fixture import saved_catalog

            source = provider()
            saved_catalog(source)
            case = Case(sessions, standalone, Clock(), auto=True, sources=source)
        else:
            case = Case(sessions, standalone, Clock(), auto=True)
        for _ in range(25):
            case.worker.sweep()
            if case.view()["state"] == "COMPLETED":
                break
            for item in case.jobs():
                if item["status"] == "QUEUED":
                    case.approve("DISPATCH", job=item)
                elif item["status"] in {"RECEIPT_KNOWN", "POLLING"}:
                    case.approve("TRACK_RECEIPT", job=item)
        assert case.view()["state"] == "COMPLETED"
        with case.repo.sessions() as db:
            original = db.scalar(select(Candidate).filter_by(campaign_id=case.id, local_ref="root-1"))
        app.state.campaign_service = case.service
        record = {"requests": [], "offline_posts": case.count("POST"), "alpha": original.id, "campaign": case.id}
        offline = {"down": False}

        @app.middleware("http")
        async def count_routes(request, call_next):
            route = request.url.path
            if route.startswith("/api/"):
                record["requests"].append((request.method, route))
            if offline["down"] and route.endswith("/observer"):
                return Response(status_code=503)
            return await call_next(request)

        @app.get("/fixture-observer/action/{action}")
        def act(action: str):
            if action == "event":
                case.clock.now += timedelta(seconds=5)
                with case.repo.write() as db:
                    events.record(db, case.id, "after-web-open", case.clock(), step="ladder",
                                  status="OBSERVED", candidate="root-1", reason="Mốc vừa ghi", phase="TRAIN")
            if action == "correction" and audit:
                with case.repo.write() as db:
                    item = db.scalar(select(Event).filter_by(campaign_id=case.id, source_key="ladder-fixture"))
                    events.record(db, case.id, "browser-correction", case.clock(), step="ladder", status="CORRECTED",
                                  phase="TRAIN", corrects=item.cursor, reason="Đính chính offline")
            if action == "admission-off" and release:
                from app.core.config import get_settings

                os.environ["ACE_CAMPAIGN_ADMISSION_ENABLED"] = "false"
                get_settings.cache_clear()
            if action == "down":
                offline["down"] = True
            if action == "up":
                offline["down"] = False
            if action == "rotate":
                case.owner, case.generation = "new-fixture-account", "g2"
            return {"ok": True}

        fallback = next(i for i, route in enumerate(app.router.routes) if getattr(route, "name", None) == "spa")
        app.router.routes.insert(fallback, app.router.routes.pop())

        with closing(listener):
            server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="on"))
            thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
            thread.start()
            try:
                deadline = time.monotonic() + 20
                while not server.started and thread.is_alive() and time.monotonic() < deadline:
                    time.sleep(0.05)
                assert server.started, "The offline fixture failed to start."
                report = output / "observer-browser.json"
                script = {True: "campaignSources029.browser.cjs", False: "campaign029.browser.cjs"}[sources]
                if comparison:
                    script = "campaignComparison029.browser.cjs"
                elif directions:
                    script = "campaignDirections029.browser.cjs"
                elif allocations:
                    script = "campaignAllocation029.browser.cjs"
                command = ["node", str(root / "frontend/tests" / script),
                           f"http://127.0.0.1:{port}", case.id, original.id, str(report)]
                if audit or release:
                    command.append("--release" if release else "--audit")
                result = subprocess.run(command, cwd=root / "frontend", timeout=100, check=False)
            finally:
                server.should_exit = True
                thread.join(timeout=10)
                engine.dispose()
        record.update(external_attempts=len(guard.attempts), offline_posts_after=case.count("POST"))
        (output / "observer-backend.json").write_text(json.dumps(record, indent=2), encoding="utf-8")
        forbidden = ("/api/session", "/api/data/options", "/api/update", "/api/account-research", "/api/meta/jobs")
        assert all(not endpoint.startswith(forbidden) for _, endpoint in record["requests"])
        assert record["offline_posts_after"] == record["offline_posts"]
        assert not guard.attempts
        assert result.returncode == 0, "Edge failed the campaign observer smoke test."


if __name__ == "__main__":
    root, dist, out = (Path(value).resolve() for value in sys.argv[1:4])
    mode = sys.argv[4:]
    run(root, dist, out, comparison=mode == ["--comparison"], sources=mode == ["--sources"],
        directions=mode == ["--directions"], allocations=mode == ["--allocations"], audit=mode == ["--audit"],
        release=mode == ["--release"])
