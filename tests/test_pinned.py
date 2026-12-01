"""Stacks of stock images pinned in compose (vaultwarden/server:1.32.0), not DEPLOY_TAG.

The git ref is the release: a deploy checks it out and brings up what its
compose file pins, skipping services whose config and image are unchanged,
and a revert checks out the previous commit and brings back what it pins.
"""

import copy

import pytest

from flow_deploy import compose, config, containers, deployed
from flow_deploy.deploy import deploy
from tests.fake_host import COMPOSE_CMD, FakeHost
from tests.helpers import app, chdir, record, stack

PINNED = stack(
    web=app(100, image="ghcr.io/plausible/community-edition:v2.1.0"),
    kuma=app(200, "drain-first", image="louislam/uptime-kuma:1.23"),
    vault=app(300, "drain-first", image="vaultwarden/server:1.32.0"),
)
RUNNING = {"web": ["v2.1.0"], "kuma": ["1.23"], "vault": ["1.32.0"]}


def release(base=PINNED, **images):
    """``base`` with some services' images (or labels, via a dict) changed."""
    out = copy.deepcopy(base)
    for name, change in images.items():
        if isinstance(change, dict):
            out["services"][name]["labels"].update(change)
        else:
            out["services"][name]["image"] = change
    return out


def seed_record(host, tag="v1"):
    """The record a deploy of what's checked out would have left."""
    rendered = host._rendered("x")
    resources = {s.name: s.resources for s in config.parse_services(rendered)}
    deployed.write(tag, host.sha, resources)


@pytest.fixture
def host(monkeypatch, tmp_path):
    chdir(monkeypatch, tmp_path)
    h = FakeHost(copy.deepcopy(PINNED), running=RUNNING).install(monkeypatch)
    h.releases["prev123abc"] = copy.deepcopy(PINNED)
    seed_record(h)
    return h


def ids(host):
    return {c.service: c.id for c in host.ctrs if c.state == "running"}


def ups(host):
    return [c for c in host.commands() if " up " in f" {c} "]


def test_bump_deploys_only_the_changed_service(host, tmp_path):
    host.releases["v2"] = release(vault="vaultwarden/server:1.33.0")
    before = ids(host)
    assert deploy(tag="v2", cmd=COMPOSE_CMD) == 0
    assert host.running() == {"web": ["v2.1.0"], "kuma": ["1.23"], "vault": ["1.33.0"]}
    after = ids(host)
    assert after["web"] == before["web"] and after["kuma"] == before["kuma"]
    assert all(c.endswith(" vault") for c in ups(host))
    assert record(tmp_path)["tag"] == "v2"
    assert host.sha == "v2"


def test_nothing_changed_restarts_nothing(host, capsys):
    host.releases["v2"] = release()
    assert deploy(tag="v2", cmd=COMPOSE_CMD) == 0
    assert ups(host) == []
    out = capsys.readouterr().out
    assert out.count("unchanged; not redeploying") == 3
    assert "vault: vaultwarden/server:1.32.0 (pinned in compose)" in out


def test_without_a_record_of_resources_everything_is_redeployed_once(host, tmp_path):
    """A host brought up by hand, or by an older flow-deploy: no digests to compare."""
    deployed.write("v1", "prev123abc")
    host.releases["v2"] = release()
    assert deploy(tag="v2", cmd=COMPOSE_CMD) == 0
    assert {c.rsplit(" ", 1)[1] for c in ups(host)} == {"web", "kuma", "vault"}
    assert set(record(tmp_path)["resources"]) == {"web", "kuma", "vault"}


def test_renamed_volume_redeploys_the_service_that_mounts_it(host):
    """compose's config hash for the service doesn't change; its resources do."""
    mount = [{"type": "volume", "source": "data", "target": "/data"}]
    for compose_dict in (host.compose, host.releases["prev123abc"]):
        compose_dict["services"]["vault"]["volumes"] = mount
        compose_dict["volumes"] = {"data": {"name": "proj_data"}}
    seed_record(host)
    host.releases["v2"] = copy.deepcopy(host.compose)
    host.releases["v2"]["volumes"] = {"data": {"name": "vault_data_v2"}}
    assert deploy(tag="v2", cmd=COMPOSE_CMD) == 0
    assert {c.rsplit(" ", 1)[1] for c in ups(host)} == {"vault"}


def test_switch_to_a_pinned_image_reverts_to_the_running_release_tag(monkeypatch, tmp_path):
    """web ran v1 by DEPLOY_TAG; the release pins it. A revert goes back by v1."""
    chdir(monkeypatch, tmp_path)
    tagged = stack(web=app(100), vault=app(200, "drain-first", image="vaultwarden/server:1.32.0"))
    host = FakeHost(copy.deepcopy(tagged), running={"web": ["v1"], "vault": ["1.32.0"]})
    host.install(monkeypatch)
    host.releases["prev123abc"] = copy.deepcopy(tagged)
    host.releases["v2"] = release(
        tagged, web="ghcr.io/myorg/myapp:pinned", vault="vaultwarden/server:1.33.0"
    )
    host.unhealthy.add("1.33.0")
    assert deploy(tag="v2", cmd=COMPOSE_CMD) == 1
    assert host.running() == {"web": ["v1"], "vault": ["1.32.0"]}
    web_envs = [e for c, e in zip(host.calls, host.envs) if c[-1] == "web" and "up" in c]
    assert web_envs[-1]["DEPLOY_TAG"] == "v1"


def test_label_only_change_replaces_the_container(host):
    host.releases["v2"] = release(web={"traefik.enable": "true"})
    before = ids(host)
    assert deploy(tag="v2", cmd=COMPOSE_CMD) == 0
    assert ids(host)["web"] != before["web"]
    assert ids(host)["vault"] == before["vault"]


def test_revert_brings_back_the_previous_images_and_config(host, tmp_path):
    """A failed vault bump also reverts web's label change, though web's image
    didn't change: the revert goes by container, not image."""
    host.releases["v2"] = release(web={"traefik.enable": "true"}, vault="vaultwarden/server:1.33.0")
    original = {c.service: c.config_hash for c in host.ctrs}
    host.unhealthy.add("1.33.0")
    assert deploy(tag="v2", cmd=COMPOSE_CMD) == 1
    assert host.running() == RUNNING
    assert {c.service: c.config_hash for c in host.ctrs if c.state == "running"} == original
    assert host.sha == "prev123abc"
    assert (record(tmp_path)["tag"], record(tmp_path)["sha"]) == ("v1", "prev123abc")


def test_revert_without_a_matching_record_records_the_previous_commit(host, tmp_path):
    (tmp_path / ".git" / "deploy-tag").write_text('{"tag": "v0", "sha": "older"}')
    host.releases["v2"] = release(vault="vaultwarden/server:1.33.0")
    host.unhealthy.add("1.33.0")
    assert deploy(tag="v2", cmd=COMPOSE_CMD) == 1
    assert record(tmp_path)["tag"] == "prev123abc"


def test_unpullable_pin_changes_nothing(host):
    host.releases["v2"] = release(vault="vaultwarden/server:9.9.9")
    host.unpullable.add("9.9.9")
    before = ids(host)
    assert deploy(tag="v2", cmd=COMPOSE_CMD) == 1
    assert ids(host) == before
    assert ups(host) == []
    assert host.sha == "prev123abc"


def test_a_service_that_isnt_running_is_started(host):
    host.ctrs = [c for c in host.ctrs if c.service != "kuma"]
    host.releases["v2"] = release()
    assert deploy(tag="v2", cmd=COMPOSE_CMD) == 0
    assert host.running()["kuma"] == ["1.23"]
    assert all(c.endswith(" kuma") for c in ups(host))


@pytest.mark.parametrize(
    "failing",
    [
        "config --hash web",
        "config-hash",
        "docker image inspect --format {{.Id}} ghcr.io/plausible",
    ],
)
def test_a_service_that_cant_be_compared_is_redeployed(host, failing):
    host.releases["v2"] = release()
    host.fail(failing)
    assert deploy(tag="v2", cmd=COMPOSE_CMD) == 0
    assert any(c.endswith(" web") for c in ups(host))


@pytest.mark.parametrize("trouble", ["unhealthy", "restarting"])
def test_an_unchanged_service_that_isnt_serving_is_redeployed(host, trouble):
    """Skipping it would report success with nothing healthy serving."""
    host.releases["v2"] = release()
    vault = next(c for c in host.ctrs if c.service == "vault")
    if trouble == "restarting":
        vault.state = "restarting"
    else:
        host.unhealthy_services.add(("vault", "1.32.0"))
    code = deploy(tag="v2", cmd=COMPOSE_CMD)
    assert any(c.endswith(" vault") for c in ups(host))
    # Unhealthy before and after: the revert can't restore it healthy either.
    assert code == (3 if trouble == "unhealthy" else 0)


def test_an_unchanged_service_without_a_healthcheck_is_skipped(monkeypatch, tmp_path):
    chdir(monkeypatch, tmp_path)
    plain = stack(vault=app(skip=True, healthcheck=False, image="vaultwarden/server:1.32.0"))
    host = FakeHost(plain, running={"vault": ["1.32.0"]}).install(monkeypatch)
    host.releases["v2"] = plain
    seed_record(host)
    host.unhealthy_services.add(("vault", "1.32.0"))  # never asked: health is skipped
    assert deploy(tag="v2", cmd=COMPOSE_CMD) == 0
    assert ups(host) == []


def test_unversioned_image_redeploys_when_upstream_moves_and_warns(monkeypatch, tmp_path, capsys):
    chdir(monkeypatch, tmp_path)
    host = FakeHost(stack(web=app(image="example/thing")), running={"web": ["latest"]})
    host.install(monkeypatch)
    host.releases["v2"] = host.compose
    host.registry["latest"] = "sha256:" + "f" * 64  # upstream pushed a new build
    assert deploy(tag="v2", cmd=COMPOSE_CMD) == 0
    assert host.running_images() == {"web": ["sha256:" + "f" * 64]}
    assert "web's image (example/thing) is neither pinned" in capsys.readouterr().err


def test_mixed_stack_revert_records_the_tagged_services_tag(monkeypatch, tmp_path):
    chdir(monkeypatch, tmp_path)
    mixed = stack(web=app(100), vault=app(200, "drain-first", image="vaultwarden/server:1.32.0"))
    host = FakeHost(copy.deepcopy(mixed), running={"web": ["v1"], "vault": ["1.32.0"]})
    host.install(monkeypatch)
    host.releases["prev123abc"] = copy.deepcopy(mixed)
    host.releases["v2"] = release(mixed, vault="vaultwarden/server:1.33.0")
    host.unhealthy.add("1.33.0")
    assert deploy(tag="v2", cmd=COMPOSE_CMD) == 1
    assert host.running() == {"web": ["v1"], "vault": ["1.32.0"]}
    assert record(tmp_path)["tag"] == "v1"


def test_dry_run_says_unchanged_pinned_services_are_skipped(host, capsys):
    assert deploy(tag="v2", dry_run=True, cmd=COMPOSE_CMD) == 0
    out = capsys.readouterr().out
    assert "would pull vaultwarden/server:1.32.0" in out
    assert "(skipped if its config and image are unchanged)" in out


# ---------------------------------------------------------------------------
# What's deployed: the checked-out commit, named by the record if it matches
# ---------------------------------------------------------------------------


@pytest.fixture
def lookup(host, monkeypatch):
    monkeypatch.setattr(compose, "resolve_command", lambda: list(COMPOSE_CMD))
    return host


def test_current_is_the_checked_out_commit_without_a_record(lookup):
    deployed.clear()
    assert deployed.current() == (
        "prev123abc",
        "checked-out commit (app images pinned in compose)",
    )


def test_current_is_the_recorded_ref_when_it_matches_head(lookup):
    deployed.write("v1", sha="prev123abc")
    assert deployed.current()[0] == "v1"


def test_current_ignores_a_record_of_another_commit(lookup):
    deployed.write("v0", sha="older")
    assert deployed.current()[0] == "prev123abc"


def test_current_cant_tell_without_head(lookup):
    lookup.fail("git rev-parse HEAD")
    tag, why = deployed.current()
    assert tag is None and "checked-out commit is unknown" in why


def test_current_in_a_mixed_stack_ignores_pinned_services(monkeypatch, tmp_path):
    chdir(monkeypatch, tmp_path)
    mixed = stack(web=app(100), vault=app(200, image="vaultwarden/server:1.32.0"))
    FakeHost(mixed, running={"web": ["v1"], "vault": ["1.32.0"]}).install(monkeypatch)
    assert deployed.current(COMPOSE_CMD) == ("v1", "running containers")


# ---------------------------------------------------------------------------
# The config hash, from compose and from containers
# ---------------------------------------------------------------------------


def test_config_hash_parses_its_service(mock_process):
    from flow_deploy.process import Result

    mock_process.responses.append(Result(0, "web abc123\n", ""))
    assert compose.config_hash("web", cmd=COMPOSE_CMD) == "abc123"
    assert mock_process.calls[0][1] == COMPOSE_CMD + ["config", "--hash", "web"]


@pytest.mark.parametrize("returncode, out", [(1, ""), (0, "other abc\n"), (0, "web\n")])
def test_config_hash_none_when_compose_cant_say(mock_process, returncode, out):
    from flow_deploy.process import Result

    mock_process.responses.append(Result(returncode, out, ""))
    assert compose.config_hash("web", cmd=COMPOSE_CMD) is None


def test_config_hashes_maps_short_ids(mock_process):
    from flow_deploy.process import Result

    mock_process.responses.append(Result(0, "aaa111xyz h1\nbbb222xyz \n", ""))
    assert containers.config_hashes(["aaa111", "bbb222"]) == {"aaa111": "h1", "bbb222": ""}


def test_config_hashes_empty_makes_no_call(mock_process):
    assert containers.config_hashes([]) == {}
    assert mock_process.calls == []


@pytest.mark.parametrize("returncode, out", [(1, ""), (0, "aaa111xyz h1\n")])
def test_config_hashes_none_on_failure_or_missing(mock_process, returncode, out):
    from flow_deploy.process import Result

    mock_process.responses.append(Result(returncode, out, ""))
    assert containers.config_hashes(["aaa111", "ccc333"]) is None


def test_resources_digest_covers_what_the_service_uses():
    def digest(top):
        compose_dict = {
            "services": {
                "web": {
                    "labels": {"deploy.role": "app"},
                    "networks": {"front": None},
                    "volumes": [
                        {"type": "volume", "source": "data", "target": "/data"},
                        {"type": "bind", "source": "/etc/x", "target": "/x"},
                    ],
                    "secrets": [{"source": "key"}],
                }
            },
            **top,
        }
        return config.parse_services(compose_dict)[0].resources

    base = {
        "networks": {"front": {"name": "traefik"}},
        "volumes": {"data": {"name": "d1"}},
        "secrets": {"key": {"file": "/run/a"}},
    }
    same = digest(base)
    assert digest({**base, "volumes": {"data": {"name": "d2"}}}) != same
    assert digest({**base, "secrets": {"key": {"file": "/run/b"}}}) != same
    assert digest({**base, "networks": {"front": {"name": "other"}}}) != same
    assert digest({**base, "configs": {"unused": {"file": "/x"}}}) == same
