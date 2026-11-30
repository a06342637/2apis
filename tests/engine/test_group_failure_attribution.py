"""A scoped key must never attribute an unsubmitted request to a foreign provider."""

import pytest

from src.db.groups import CredentialGroupRepository
from src.engine.executor import Executor, ExecutorDeps, NoHealthyCredential
from src.engine.scheduler import Scheduler
from src.request_context import set_api_key_group_scope, set_api_key_id
from src.stats.collector import StatsCollector
from src.stats.groups import capture_group_scope
from src.stats.query import StatsQuery
from tests.api._support import RejectProvider
from tests.helpers.chat import chat_request
from tests.helpers.events import GOOD

MODEL = "deepseek-v4.1-flash-1017"


@pytest.mark.parametrize("stream", [False, True])
async def test_paused_codearts_group_stays_scoped_and_keeps_failure_group(repo, stream):
    credentials, db = repo
    selected = credentials.add(provider="codearts", credential_data={"token": "selected"})
    credentials.add(provider="codearts", credential_data={"token": "foreign-codearts"})
    credentials.add(provider="codebuddy", credential_data={"token": "foreign-codebuddy"})
    db.connect().execute("UPDATE credentials SET enabled=0 WHERE id=?", (selected,))
    db.connect().commit()
    groups = CredentialGroupRepository(db)
    group = groups.create("codearts", "B分组-CodeArts", [selected])
    codearts, codebuddy = RejectProvider("codearts", [GOOD]), RejectProvider("codebuddy", [GOOD])
    collector = StatsCollector(db)
    executor = Executor(ExecutorDeps(
        providers={"codebuddy": codebuddy, "codearts": codearts}, credentials=credentials,
        scheduler=Scheduler(), default_model=MODEL, stats=collector,
        model_aliases={"codebuddy": {MODEL: MODEL}, "codearts": {MODEL: MODEL}}))
    try:
        set_api_key_group_scope(capture_group_scope((group["id"],), groups))
        request = chat_request(MODEL)
        if stream:
            frames = [frame async for frame in executor.stream(request, credential_ids=(selected,))]
            assert b"no_healthy_credential" in b"".join(frames)
        else:
            with pytest.raises(NoHealthyCredential):
                await executor.complete(request, credential_ids=(selected,))
        assert codearts.calls == codebuddy.calls == 0
        events = StatsQuery(db).events()["events"]
        assert len(events) == 1
        assert events[0]["provider"] == "codearts" and events[0]["credential_id"] is None
        assert events[0]["error_type"] == "no_healthy_credential"
        assert events[0]["credential_groups"] == [{"id": group["id"], "name": group["name"]}]
    finally:
        set_api_key_id(None)


@pytest.mark.parametrize("missing", [False, True])
def test_scoped_failure_without_matching_provider_does_not_guess(repo, missing):
    credentials, _db = repo
    selected = credentials.add(provider="codearts", credential_data={"token": "selected"})
    executor = Executor(ExecutorDeps(
        providers={"codebuddy": RejectProvider("codebuddy", [GOOD])}, credentials=credentials,
        scheduler=Scheduler(), default_model=MODEL))
    request = chat_request(MODEL)
    target = executor.resolve_target(request)
    with executor._request_scope(MODEL, credential_ids=("missing" if missing else selected,)):
        assert executor._attribution_provider(target, "-") == "-"
        assert executor._attribution_provider(target, "codearts") == "codearts"
