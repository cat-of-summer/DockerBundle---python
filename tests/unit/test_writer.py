"""Staging rules for the build context, and how baked services' labels are re-emitted."""

from __future__ import annotations

import yaml

from core.model import (
    BundlePlan,
    EnvVar,
    Origin,
    PlannedService,
    PortSpec,
    ServiceSpec,
    SupervisorProgram,
)
from render import writer
from render.writer import _labels, _required_env, stage_file


def _service(slug, labels=None, ports=(), raw_ports=(), published="", shm_size=""):
    return PlannedService(
        spec=ServiceSpec(
            slug=slug,
            name=slug,
            package=slug,
            origin=Origin.COMPOSE,
            raw_labels=dict(labels or {}),
            raw_ports=list(raw_ports),
            shm_size=shm_size,
        ),
        recipe_name="test",
        bakeable=True,
        ports=[PortSpec(container=c, original=o, published=published) for o, c in ports],
    )


def test_crlf_is_normalised_when_staging(tmp_path):
    # A Windows checkout hands us CRLF. Copied verbatim into the image, a shebang ending
    # in \r makes the Linux kernel report "no such file or directory".
    source = tmp_path / "entrypoint.sh"
    source.write_bytes(b"#!/bin/sh\r\nset -e\r\nexec \"$@\"\r\n")

    destination = tmp_path / "staged.sh"
    stage_file(source, destination)

    assert b"\r\n" not in destination.read_bytes()
    assert destination.read_bytes() == b'#!/bin/sh\nset -e\nexec "$@"\n'


def test_staging_is_byte_identical_regardless_of_line_endings(tmp_path):
    # The context digest recorded in the lock file must not depend on how git checked
    # the sources out, or the same commit produces different lock files per platform.
    crlf = tmp_path / "crlf.conf"
    crlf.write_bytes(b"server {\r\n    listen 80;\r\n}\r\n")
    lf = tmp_path / "lf.conf"
    lf.write_bytes(b"server {\n    listen 80;\n}\n")

    stage_file(crlf, tmp_path / "a")
    stage_file(lf, tmp_path / "b")

    assert (tmp_path / "a").read_bytes() == (tmp_path / "b").read_bytes()


def test_binary_files_are_copied_untouched(tmp_path):
    # 0x0d 0x0a inside binary content is data, not a line ending.
    payload = b"\x89PNG\r\n\x1a\n\x00\x01\x02\r\n\xff"
    source = tmp_path / "image.png"
    source.write_bytes(payload)

    destination = tmp_path / "out.png"
    stage_file(source, destination)

    assert destination.read_bytes() == payload


def test_invalid_utf8_is_copied_untouched(tmp_path):
    payload = b"\xff\xfe\x00binary\r\ndata"
    source = tmp_path / "blob.bin"
    source.write_bytes(payload)

    destination = tmp_path / "out.bin"
    stage_file(source, destination)

    assert destination.read_bytes() == payload


def test_base_image_arg_precedes_every_from(tmp_path):
    # An ARG written after a FROM belongs to that stage alone. With a rootfs import in
    # front of it, `FROM ${BASE_IMAGE}` then expands to nothing and the build dies with
    # "base name should not be blank" — which no bundle without imports ever hits.
    plan = BundlePlan(name="b", base_images={"cpu": "debian:bookworm-slim"})
    plan.stages = [("svc_x", "example.com/x:1")]
    plan.rootfs_stages = ["svc_x"]

    writer.render(plan, tmp_path / "dist")
    lines = (tmp_path / "dist" / "Dockerfile").read_text(encoding="utf-8").splitlines()

    arg = next(i for i, line in enumerate(lines) if line.startswith("ARG BASE_IMAGE="))
    first_from = next(i for i, line in enumerate(lines) if line.startswith("FROM "))
    assert arg < first_from


# ---------------------------------------------------------------------------
# published ports
# ---------------------------------------------------------------------------


def test_published_port_keeps_the_env_reference():
    # Resolving it here would freeze the host port into the generated compose, and the
    # deployment's .env — the whole point of shipping one — could no longer move it.
    plan = BundlePlan(name="b")
    plan.baked = [
        _service(
            "nginx",
            ports=[(80, 80)],
            raw_ports=["${EXTERNAL_ACCESS}"],
            published="127.0.0.1:8089",
        )
    ]
    plan.env_renames = {"nginx": {"EXTERNAL_ACCESS": "NGINX_EXTERNAL_ACCESS"}}
    assert writer._published(plan) == ["${NGINX_EXTERNAL_ACCESS}"]


def test_published_port_falls_back_to_a_literal_once_remapped():
    # The variable spells out a container port the service no longer listens on.
    plan = BundlePlan(name="b")
    plan.baked = [
        _service(
            "web",
            ports=[(80, 20000)],
            raw_ports=["${EXTERNAL_ACCESS}"],
            published="127.0.0.1:8080",
        )
    ]
    assert writer._published(plan) == ["127.0.0.1:20000:20000"]


def test_published_port_falls_back_when_entries_cannot_be_paired():
    # One `ports:` entry interpolated to nothing and was dropped, so index N of the raw
    # list no longer describes port N.
    plan = BundlePlan(name="b")
    service = _service("web", ports=[(80, 80)], published="127.0.0.1:8080")
    service.spec.raw_ports = ["${A}", "${B}"]
    plan.baked = [service]
    assert writer._published(plan) == ["127.0.0.1:8080:80"]


def test_port_the_source_never_published_stays_private():
    # php-fpm's 9000 is reached by nginx over loopback inside the container. Publishing
    # it anyway makes two bundles on one host fight over the same host port.
    plan = BundlePlan(name="b")
    plan.baked = [_service("php", ports=[(9000, 9000)]), _service("moved", ports=[(9000, 20000)])]
    assert writer._published(plan) == []


def test_publish_none_drops_a_published_port():
    plan = BundlePlan(name="b")
    service = _service(
        "nginx", ports=[(80, 80)], raw_ports=["${EXTERNAL_ACCESS}"], published="127.0.0.1:8080"
    )
    service.publish = {80: "none"}
    plan.baked = [service]
    assert writer._published(plan) == []


def test_publish_spec_targets_the_port_the_service_ended_up_on():
    plan = BundlePlan(name="b")
    service = _service("php", ports=[(9000, 20001)])
    service.publish = {9000: "127.0.0.1:9100"}
    plan.baked = [service]
    assert writer._published(plan) == ["127.0.0.1:9100:20001"]


def test_instance_keeps_the_packages_value_or_falls_back_to_the_bundle_name():
    plan = BundlePlan(name="cryptodb")
    assert writer._instance(plan) == "_cryptodb"
    plan.env = [EnvVar(key="INSTANCE", value="_crypto", source="global")]
    assert writer._instance(plan) == "_crypto"


def test_shm_size_is_carried_over():
    # Dropping it leaves Chromium on Docker's 64 MB default, where long pages crash
    # intermittently — the worst kind of regression to trace back to packaging.
    plan = BundlePlan(name="b")
    plan.baked = [_service("playwright", shm_size="${PLAYWRIGHT_SHM_SIZE:-2gb}")]
    value, warnings = writer._shm_size(plan)
    assert value == "${PLAYWRIGHT_SHM_SIZE:-2gb}"
    assert not warnings


def test_conflicting_shm_size_keeps_the_first_and_warns():
    plan = BundlePlan(name="b")
    plan.baked = [_service("a", shm_size="2gb"), _service("b", shm_size="512m")]
    value, warnings = writer._shm_size(plan)
    assert value == "2gb"
    assert any("shm_size" in warning for warning in warnings)


# ---------------------------------------------------------------------------
# labels
# ---------------------------------------------------------------------------


def test_labels_are_carried_over_unresolved():
    # Baked to a literal, the routing domain could no longer be set from the .env.
    plan = BundlePlan(name="b")
    plan.baked = [
        _service(
            "nginx",
            {
                "traefik.enable": "${TRAEFIK_ENABLE}",
                "traefik.http.routers.web.rule": "Host(`${TRAEFIK_DOMAIN}`)",
            },
        )
    ]
    labels, warnings = _labels(plan)
    assert "traefik.http.routers.web.rule=Host(`${TRAEFIK_DOMAIN}`)" in labels
    assert "traefik.enable=${TRAEFIK_ENABLE}" in labels
    assert not warnings


def test_labels_follow_a_renamed_env_key():
    plan = BundlePlan(name="b")
    plan.baked = [_service("nginx", {"traefik.http.routers.web.rule": "Host(`${TRAEFIK_DOMAIN}`)"})]
    plan.env_renames = {"nginx": {"TRAEFIK_DOMAIN": "NGINX_TRAEFIK_DOMAIN"}}
    labels, _ = _labels(plan)
    assert labels == ["traefik.http.routers.web.rule=Host(`${NGINX_TRAEFIK_DOMAIN}`)"]


def test_loadbalancer_port_follows_a_remapped_service():
    # The second nginx was pushed off :80; a router still aimed at 80 would reach the
    # first one's server block.
    plan = BundlePlan(name="b")
    plan.baked = [
        _service(
            "web",
            {"traefik.http.services.web.loadbalancer.server.port": "80"},
            ports=[(80, 20000)],
        )
    ]
    labels, _ = _labels(plan)
    assert labels == ["traefik.http.services.web.loadbalancer.server.port=20000"]


def test_same_reference_written_differently_is_not_a_conflict():
    # One package spells the fallback out, the other does not. Both resolve alike once
    # the key is set, so warning about it would only teach people to ignore warnings.
    plan = BundlePlan(name="b")
    plan.baked = [
        _service("nginx", {"traefik.enable": "${TRAEFIK_ENABLE:-true}"}),
        _service("vnu", {"traefik.enable": "${TRAEFIK_ENABLE}"}),
    ]
    labels, warnings = _labels(plan)
    # The spelling with a fallback wins: it also survives a .env that omits the key.
    assert labels == ["traefik.enable=${TRAEFIK_ENABLE:-true}"]
    assert not warnings


def test_fallback_spelling_wins_regardless_of_order():
    plan = BundlePlan(name="b")
    plan.baked = [
        _service("vnu", {"traefik.enable": "${TRAEFIK_ENABLE}"}),
        _service("nginx", {"traefik.enable": "${TRAEFIK_ENABLE:-true}"}),
    ]
    labels, warnings = _labels(plan)
    assert labels == ["traefik.enable=${TRAEFIK_ENABLE:-true}"]
    assert not warnings


def test_different_variables_are_still_a_conflict():
    # What prefixing TRAEFIK_ENABLE would produce: two keys, one container label.
    plan = BundlePlan(name="b")
    plan.baked = [
        _service("nginx", {"traefik.enable": "${NGINX_TRAEFIK_ENABLE}"}),
        _service("vnu", {"traefik.enable": "${VNU_TRAEFIK_ENABLE}"}),
    ]
    labels, warnings = _labels(plan)
    assert labels == ["traefik.enable=${NGINX_TRAEFIK_ENABLE}"]
    assert any("docker-bundle.yml" in warning for warning in warnings)


def test_manifest_labels_override_the_services():
    plan = BundlePlan(name="b")
    plan.baked = [_service("nginx", {"traefik.enable": "${NGINX_TRAEFIK_ENABLE}"})]
    labels, _ = _labels(plan, {"traefik.enable": "false"})
    assert labels == ["traefik.enable=false"]


def test_conflicting_label_keeps_the_first_and_warns():
    plan = BundlePlan(name="b")
    plan.baked = [
        _service("nginx", {"traefik.enable": "true"}),
        _service("vnu", {"traefik.enable": "false"}),
    ]
    labels, warnings = _labels(plan)
    assert labels == ["traefik.enable=true"]
    assert any("traefik.enable" in warning and "vnu" in warning for warning in warnings)


def test_identical_labels_from_two_services_are_not_a_conflict():
    plan = BundlePlan(name="b")
    plan.baked = [
        _service("nginx", {"traefik.enable": "${TRAEFIK_ENABLE}"}),
        _service("vnu", {"traefik.enable": "${TRAEFIK_ENABLE}"}),
    ]
    labels, warnings = _labels(plan)
    assert labels == ["traefik.enable=${TRAEFIK_ENABLE}"]
    assert not warnings


# ---------------------------------------------------------------------------
# required environment
# ---------------------------------------------------------------------------


def test_required_env_collects_both_places_a_renamed_key_is_read():
    # supervisord expands the name for the program; the init phase exports it around the
    # service's own entrypoint. A key missing from either one stops the container.
    plan = BundlePlan(name="b")
    plan.programs = [
        SupervisorProgram(
            name="vnu",
            command="run",
            environment={"TRAEFIK_DOMAIN": "%(ENV_VNU_TRAEFIK_DOMAIN)s"},
        )
    ]
    laravel = _service("laravel")
    laravel.init_env = {"EXTERNAL_ACCESS": "${EXTERNAL_ACCESS_PHP}"}
    plan.baked = [laravel]

    assert _required_env(plan) == ["EXTERNAL_ACCESS_PHP", "VNU_TRAEFIK_DOMAIN"]


def test_required_env_leaves_out_replica_counts():
    # The entrypoint defaults those to 1 before supervisord starts, so an absent one is
    # not a missing setting and must not fail the pre-flight check.
    plan = BundlePlan(name="b")
    plan.programs = [
        SupervisorProgram(name="php-fpm", command="run", replicas_var="LARAVEL_REPLICAS")
    ]
    assert _required_env(plan) == []


def test_required_env_is_empty_without_renames():
    # Nothing collided, so every process reads the name its package was written against.
    plan = BundlePlan(name="b")
    plan.programs = [SupervisorProgram(name="nginx", command="run")]
    plan.baked = [_service("nginx")]
    assert _required_env(plan) == []


# -- binds ------------------------------------------------------------------


def _bind_dist(tmp_path, *, is_file=False):
    from core.model import PlannedBind

    seed = tmp_path / "seed"
    if is_file:
        seed = tmp_path / "hosts.json"
        # Bytes, not text: in text mode Windows would turn \n into \r\n once more.
        seed.write_bytes(b"[]\r\n")
        bind = PlannedBind(name="hosts", target="/etc/app/hosts.json", host="./hosts.json",
                           source=seed, is_file=True)
    else:
        (seed / "nested").mkdir(parents=True)
        (seed / "properties.json").write_bytes(b"{}\r\n")
        (seed / "nested" / "extra.txt").write_text("x")
        bind = PlannedBind(name="config", target="/etc/app", host="./config", source=seed)
    plan = BundlePlan(name="stand", binds=[bind])
    output = tmp_path / "dist"
    writer.render(plan, output, image_ref="stand:test")
    return output


def test_a_directory_bind_is_mounted_shipped_and_locked(tmp_path):
    import yaml

    output = _bind_dist(tmp_path)
    compose = (output / "docker-compose.yml").read_text()

    assert "      - ${CONFIG_DIR:-./config}:/etc/app\n" in compose
    assert "\nCONFIG_DIR=./config\n" in (output / ".env.example").read_text()
    assert (output / "config" / "properties.json").read_bytes() == b"{}\n"
    assert (output / "config" / "nested" / "extra.txt").is_file()
    lock = yaml.safe_load((output / "docker-bundle.lock.yml").read_text())
    assert lock["binds"] == {
        "config": {"path": "/etc/app", "host": "./config", "env": "CONFIG_DIR"},
    }

    services = yaml.safe_load(compose)["services"]
    assert services["stand"]["volumes"] == ["${CONFIG_DIR:-./config}:/etc/app"]


def test_a_file_bind_refuses_to_create_the_host_path(tmp_path):
    import yaml

    output = _bind_dist(tmp_path, is_file=True)
    compose = yaml.safe_load((output / "docker-compose.yml").read_text())
    [mount] = compose["services"]["stand"]["volumes"]

    assert mount == {
        "type": "bind",
        "source": "${HOSTS_FILE:-./hosts.json}",
        "target": "/etc/app/hosts.json",
        "bind": {"create_host_path": False},
    }
    assert (output / "hosts.json").read_bytes() == b"[]\n"


def test_reshipping_drops_files_removed_from_the_source(tmp_path):
    from core.model import PlannedBind

    output = _bind_dist(tmp_path)
    (tmp_path / "seed" / "nested" / "extra.txt").unlink()
    (output / "config" / "local-only.txt").write_text("stale")

    bind = PlannedBind(name="config", target="/etc/app", host="./config", source=tmp_path / "seed")
    writer.render(BundlePlan(name="stand", binds=[bind]), output, image_ref="stand:test")

    assert not (output / "config" / "nested" / "extra.txt").exists()
    assert not (output / "config" / "local-only.txt").exists()


def test_no_binds_leaves_the_lock_without_the_key(tmp_path):
    import yaml

    output = tmp_path / "dist"
    writer.render(BundlePlan(name="stand"), output, image_ref="stand:test")
    assert "binds" not in yaml.safe_load((output / "docker-bundle.lock.yml").read_text())


def test_a_read_only_bind_is_mounted_ro_and_locked(tmp_path):
    import yaml

    from core.model import PlannedBind

    bind = PlannedBind(name="config", target="/etc/app", host="./config", read_only=True)
    output = tmp_path / "dist"
    writer.render(BundlePlan(name="stand", binds=[bind]), output, image_ref="stand:test")

    compose = yaml.safe_load((output / "docker-compose.yml").read_text())
    assert compose["services"]["stand"]["volumes"] == ["${CONFIG_DIR:-./config}:/etc/app:ro"]
    lock = yaml.safe_load((output / "docker-bundle.lock.yml").read_text())
    assert lock["binds"]["config"]["read_only"] is True



def test_an_unshipped_directory_bind_gets_a_kept_empty_directory(tmp_path):
    from core.model import PlannedBind

    bind = PlannedBind(name="plugins", target="/agent/plugins", host="./plugins")
    output = tmp_path / "dist"
    (output / "plugins").mkdir(parents=True)
    (output / "plugins" / "local.php").write_text("mine")

    writer.render(BundlePlan(name="stand", binds=[bind]), output, image_ref="stand:test")

    assert (output / "plugins" / ".gitkeep").is_file()
    assert (output / "plugins" / "local.php").read_text() == "mine"


# -- module -----------------------------------------------------------------


def _module_dist(tmp_path):
    from core.model import PlannedBind, PlannedModule, SupervisorProgram

    seed = tmp_path / "seed"
    seed.mkdir()
    (seed / "settings.php").write_text("<?php return [];\n")
    module = PlannedModule(
        prefix="AGENT", context="services/agent", data="./data", hooks="/etc/toolkit",
        hooks_host="hooks/agent",
    )
    binds = [
        PlannedBind(name="config", target="/agent/config", host="./data/config", source=seed,
                    seed=True, root="./data", root_env="AGENT_DATA"),
        PlannedBind(name="tools", target="/agent/tools", host="./data/tools", read_only=True,
                    root="./data", root_env="AGENT_DATA"),
        PlannedBind(name="keys", target="/agent/keys", host="./keys"),
    ]
    plan = BundlePlan(name="agent", binds=binds, module=module)
    plan.programs = [SupervisorProgram(name="api", command="run")]
    output = tmp_path / "dist"
    writer.render(plan, output, image_ref="agent:test")
    return output


def test_a_module_compose_is_a_named_project_with_build_logs_and_hooks(tmp_path):
    import yaml

    output = _module_dist(tmp_path)
    compose = yaml.safe_load((output / "docker-compose.yml").read_text())

    assert compose["name"] == "agent${INSTANCE:-}"
    service = compose["services"]["agent"]
    assert service["hostname"] == "agent${INSTANCE:-}"
    assert service["build"]["context"] == "${AGENT_MODULE:-services/agent}"
    assert service["build"]["args"]["HTTPS_PROXY"] == "${HTTPS_PROXY:-}"
    assert service["logging"] == {
        "driver": "json-file",
        "options": {"max-size": "${CONTAINER_LOGS_MAX_SIZE:-100m}", "max-file": "2"},
    }
    assert service["volumes"] == [
        "./${AGENT_DATA:-data}/config:/agent/config",
        "./${AGENT_DATA:-data}/tools:/agent/tools:ro",
        "${KEYS_DIR:-./keys}:/agent/keys",
        "./${AGENT_HOOKS:-hooks/agent}:/etc/toolkit:ro",
    ]


def test_a_module_env_names_one_data_root_instead_of_a_variable_per_bind(tmp_path):
    env = (_module_dist(tmp_path) / ".env.example").read_text()

    assert "\nAGENT_MODULE=.\n" in env
    assert "\nAGENT_DATA=data\n" in env
    assert "\nAGENT_HOOKS=hooks/agent\n" in env
    assert "\nCONTAINER_LOGS_MAX_SIZE=100m\n" in env
    assert "CONFIG_DIR" not in env and "TOOLS_DIR" not in env
    assert "\nKEYS_DIR=./keys\n" in env


def test_a_module_ships_data_hooks_ignores_and_seeds(tmp_path):
    output = _module_dist(tmp_path)

    assert (output / "data" / "config" / "settings.php").is_file()
    assert (output / "data" / "tools" / ".gitkeep").is_file()
    assert (output / "hooks" / "agent" / "entrypoint.d" / ".gitkeep").is_file()
    assert (output / "hooks" / "agent" / "supervisord.d" / ".gitkeep").is_file()
    assert (output / ".gitignore").read_text() == ".env\n"
    ignored = (output / ".dockerignore").read_text().splitlines()
    assert {"data/", "hooks/", ".env"} <= set(ignored)

    assert (output / "context" / "_bundle" / "seed" / "config" / "settings.php").is_file()
    assert "COPY context/_bundle/seed /usr/local/share/bundle/seed" in (
        output / "Dockerfile"
    ).read_text()
    entrypoint = (output / "entrypoint.sh").read_text()
    assert "seed_dir config /agent/config\n" in entrypoint
    assert "for hook in /etc/toolkit/entrypoint.d/*.sh" in entrypoint
    assert r"sed 's/\r$//'" in entrypoint
    assert "files = /etc/toolkit/supervisord.d/*.conf" in (output / "supervisord.conf").read_text()


def test_a_standalone_bundle_has_no_module_parts(tmp_path):
    output = tmp_path / "dist"
    writer.render(BundlePlan(name="stand"), output, image_ref="stand:test")

    compose = (output / "docker-compose.yml").read_text()
    assert "\nname:" not in compose and "logging:" not in compose and "build:" not in compose
    assert not (output / ".gitignore").exists()
    assert not (output / "hooks").exists()
    assert "seed_dir" not in (output / "entrypoint.sh").read_text()


def test_a_command_probe_is_quoted_and_checked_by_the_healthcheck(tmp_path):
    from core.model import ReadinessProbe

    db = _service("db")
    db.programs = [SupervisorProgram(name="db", command="run", priority=10)]
    app = _service("app")
    app.pre_init = ["php run migrate"]
    app.programs = [SupervisorProgram(name="app", command="run", priority=40)]
    plan = BundlePlan(name="stand", baked=[db, app])
    plan.programs = [*db.programs, *app.programs]
    plan.readiness = [
        ReadinessProbe(kind="command", target="pg_isready -q -h 127.0.0.1 -p 5432", label="db")
    ]
    output = tmp_path / "dist"
    writer.render(plan, output, image_ref="stand:test")

    entrypoint = (output / "entrypoint.sh").read_text()
    assert "wait_for command 'pg_isready -q -h 127.0.0.1 -p 5432' 30 \"db\"" in entrypoint
    healthcheck = (output / "healthcheck.sh").read_text()
    assert "sh -c 'pg_isready -q -h 127.0.0.1 -p 5432' >/dev/null 2>&1" in healthcheck


# -- gpu --------------------------------------------------------------------


class _ComposeLoader(yaml.SafeLoader):
    """Reads compose's own tags: ``!reset`` empties what extends would otherwise merge in."""


_ComposeLoader.add_constructor("!reset", lambda loader, node: loader.construct_sequence(node))


def _gpu_dist(tmp_path, gpu=None, **plan_kwargs):
    from core.manifest import Manifest
    from core.model import PlannedGpu

    manifest_gpu = Manifest.from_dict({"gpu": gpu or ["wsl"]}).gpu
    plan = BundlePlan(
        name="layout",
        gpu=PlannedGpu(env="GPU", default=manifest_gpu.default, modes=manifest_gpu.modes),
        **plan_kwargs,
    )
    output = tmp_path / "dist"
    writer.render(plan, output, image_ref="layout:test")
    return output


def test_gpu_modes_are_templates_the_bundle_extends_by_env(tmp_path):
    output = _gpu_dist(tmp_path)
    text = (output / "docker-compose.yml").read_text()
    compose = yaml.load(text, Loader=_ComposeLoader)  # noqa: S506 - a SafeLoader subclass
    services = compose["services"]

    assert services["layout"]["extends"] == {"service": "layout-gpu-${GPU:-off}"}
    # Without the reset the bundle would inherit the templates' profile and never start.
    assert "    profiles: !reset []\n" in text
    assert services["layout"]["profiles"] == []
    assert services["layout-gpu-off"] == {"profiles": ["dockerbundle-gpu"]}
    assert services["layout-gpu-wsl"] == {
        "profiles": ["dockerbundle-gpu"],
        "devices": ["/dev/dxg"],
        "volumes": ["/usr/lib/wsl:/usr/lib/wsl:ro"],
    }


def test_gpu_env_example_lists_the_modes_and_defaults_to_off(tmp_path):
    env = (_gpu_dist(tmp_path) / ".env.example").read_text()

    assert "\n# ---- gpu " in env
    assert "\n#   wsl: /dev/dxg, /usr/lib/wsl:/usr/lib/wsl:ro\n" in env
    assert "\nGPU=off\n" in env


def test_a_custom_gpu_mode_carries_its_environment_and_default(tmp_path):
    gpu = {
        "default": "dri",
        "modes": {"dri": {"devices": ["/dev/dri"], "environment": {"NOTE": 'say "hi"'}}},
    }
    output = _gpu_dist(tmp_path, gpu)
    compose = yaml.load(  # noqa: S506 - a SafeLoader subclass
        (output / "docker-compose.yml").read_text(), Loader=_ComposeLoader
    )

    assert compose["services"]["layout"]["extends"]["service"] == "layout-gpu-${GPU:-dri}"
    assert compose["services"]["layout-gpu-dri"]["environment"] == {"NOTE": 'say "hi"'}
    assert "\nGPU=dri\n" in (output / ".env.example").read_text()


def test_gpu_is_recorded_in_the_lock(tmp_path):
    lock = yaml.safe_load((_gpu_dist(tmp_path) / "docker-bundle.lock.yml").read_text())
    assert lock["gpu"] == {
        "env": "GPU",
        "default": "off",
        "modes": {"wsl": {"devices": ["/dev/dxg"], "volumes": ["/usr/lib/wsl:/usr/lib/wsl:ro"]}},
    }


def test_no_gpu_leaves_compose_env_and_lock_as_they_were(tmp_path):
    output = tmp_path / "dist"
    writer.render(BundlePlan(name="stand"), output, image_ref="stand:test")

    compose = (output / "docker-compose.yml").read_text()
    assert "extends:" not in compose and "profiles" not in compose and "-gpu-" not in compose
    assert "gpu" not in (output / ".env.example").read_text()
    assert "gpu" not in yaml.safe_load((output / "docker-bundle.lock.yml").read_text())
