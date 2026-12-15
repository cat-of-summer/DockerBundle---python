"""End-to-end planning against the sample catalogue, without touching Docker."""

from __future__ import annotations

import dataclasses
import shutil

import pytest

from core.manifest import Manifest, ServiceEntry, SourceRef
from core.model import MountMode
from discover import resolve
from plan import builder
from plan.builder import INIT_BARRIER, PlanError
from recipes.schema import ProgramRule


def plan_for(catalog, registry, slugs, **manifest_kwargs):
    discovery = resolve.collect([SourceRef(type="catalog", path=str(catalog))], catalog.parent)
    specs = [spec for spec in discovery.services if spec.slug in slugs]
    assert len(specs) == len(slugs), sorted(s.slug for s in discovery.services)

    manifest = Manifest(
        name="test",
        services={spec.slug: ServiceEntry(slug=spec.slug) for spec in specs},
        **manifest_kwargs,
    )
    return builder.build(specs, manifest, registry)


ALL = {
    "mysql",
    "laravel_nginx_laravel",
    "laravel_nginx_nginx",
    "vue_nginx_vite_vue",
    "vue_nginx_vite_nginx",
}
RESOLVED = {"env": {"EXTERNAL_ACCESS": "prefix", "VITE_API_BASE_URL": "value:/api"}}


def test_unresolved_conflicts_block_generation(catalog, registry):
    with pytest.raises(PlanError) as excinfo:
        plan_for(catalog, registry, ALL)
    assert "EXTERNAL_ACCESS" in str(excinfo.value)


def test_full_plan(catalog, registry):
    plan = plan_for(catalog, registry, ALL, **RESOLVED)

    assert {s.spec.slug for s in plan.baked} == ALL
    assert not plan.sidecars

    names = [p.name for p in plan.programs]
    # One nginx master and one php-fpm master, however many services use them.
    assert names.count("nginx") == 1
    assert names.count("php-fpm") == 1
    assert "mysql" in names
    assert "queue-laravel_nginx_laravel" in names


def test_start_order_puts_the_database_first(catalog, registry):
    plan = plan_for(catalog, registry, ALL, **RESOLVED)
    priority = {p.name: p.priority for p in plan.programs}
    assert priority["mysql"] < priority["php-fpm"]
    assert priority["php-fpm"] < priority["nginx"]


def test_only_data_services_autostart_when_there_is_init(catalog, registry):
    plan = plan_for(catalog, registry, ALL, **RESOLVED)
    for program in plan.programs:
        assert program.autostart == (program.priority < INIT_BARRIER), program.name
    assert "nginx" in plan.deferred
    assert "mysql" not in plan.deferred


def test_colliding_nginx_ports_are_separated(catalog, registry):
    plan = plan_for(catalog, registry, ALL, **RESOLVED)
    assigned = {
        slug: [p.container for p in entries] for slug, entries in plan.port_map.items() if entries
    }
    assert assigned["laravel_nginx_nginx"] == [80]
    assert assigned["vue_nginx_vite_nginx"] != [80]
    # Every assigned port is unique across the bundle.
    flat = [port for ports in assigned.values() for port in ports]
    assert len(flat) == len(set(flat))


def test_traefik_is_kept_as_a_sidecar(catalog, registry):
    plan = plan_for(catalog, registry, {"mysql", "traefik"}, **RESOLVED)
    assert [s.spec.slug for s in plan.sidecars] == ["traefik"]
    assert [s.spec.slug for s in plan.baked] == ["mysql"]


def test_state_stays_a_volume_and_code_is_baked(catalog, registry):
    plan = plan_for(catalog, registry, ALL, **RESOLVED)
    assert plan.named_volumes == {"mysql_data": "/var/lib/mysql"}

    laravel = next(s for s in plan.baked if s.spec.slug == "laravel_nginx_laravel")
    targets = {copy.target for copy in laravel.copies}
    assert "/var/www/laravel_nginx_laravel" in targets


def test_each_source_file_is_copied_once(catalog, registry):
    # A recipe rule and a leftover mount must not both place the same file.
    plan = plan_for(catalog, registry, ALL, **RESOLVED)
    for service in plan.baked:
        sources = [copy.source for copy in service.copies]
        assert len(sources) == len(set(sources)), service.spec.slug


def test_service_entrypoints_are_preserved_verbatim(catalog, registry):
    plan = plan_for(catalog, registry, ALL, **RESOLVED)
    laravel = next(s for s in plan.baked if s.spec.slug == "laravel_nginx_laravel")
    assert laravel.init_script.endswith("entrypoint-laravel_nginx_laravel.sh")
    # It runs where the code was baked, not at the original /var/www/html.
    assert laravel.init_cwd == "/var/www/laravel_nginx_laravel"


def test_copy_from_image_adds_a_stage_and_stages_nothing_locally(catalog, registry, tmp_path):
    # Lifting one directory out of an upstream image, instead of importing the whole
    # filesystem just to get at it.
    from recipes.schema import CopyRule

    recipe = registry.recipes["mysql"]
    registry.recipes["mysql"] = dataclasses.replace(
        recipe,
        copy=[
            *recipe.copy,
            CopyRule(src="/opt/tool", dest="/opt/tool", from_image="example.com/tool:1"),
        ],
    )
    plan = plan_for(catalog, registry, {"mysql"})

    assert ("img_example_com_tool_1", "example.com/tool:1") in plan.stages
    # Declared as a stage, but never merged: lifting one directory out of an image must
    # not drag the rest of it in.
    assert plan.rootfs_stages == []

    mysql = next(s for s in plan.baked if s.spec.slug == "mysql")
    lifted = next(c for c in mysql.copies if c.from_image)
    assert lifted.from_stage == "img_example_com_tool_1"

    from render import writer

    writer.render(plan, tmp_path / "dist")
    dockerfile = (tmp_path / "dist" / "Dockerfile").read_text(encoding="utf-8")
    assert "COPY --from=img_example_com_tool_1 /opt/tool /opt/tool" in dockerfile
    assert "merge-rootfs.sh" not in dockerfile


def test_recipe_can_skip_the_service_entrypoint(catalog, registry):
    # `entrypoint: skip` is for scripts that end in `exec <server>`: run_init waits for a
    # return that never comes, so the recipe starts the service itself instead.
    registry.recipes["laravel"] = dataclasses.replace(
        registry.recipes["laravel"], entrypoint="skip"
    )
    plan = plan_for(catalog, registry, ALL, **RESOLVED)
    laravel = next(s for s in plan.baked if s.spec.slug == "laravel_nginx_laravel")
    assert not laravel.init_script
    assert not any(copy.target.startswith("/usr/local/bin/entrypoint-") for copy in laravel.copies)


def test_nginx_templates_are_staged_per_service(catalog, registry):
    plan = plan_for(catalog, registry, ALL, **RESOLVED)
    for slug in ("laravel_nginx_nginx", "vue_nginx_vite_nginx"):
        service = next(s for s in plan.baked if s.spec.slug == slug)
        assert any("/tmp/nginx.conf.template" in step for step in service.pre_init)
        assert any(f"conf.d/{slug}.conf" in step for step in service.post_init)


def test_replicas_on_a_port_bound_program_warn(catalog, registry):
    discovery = resolve.collect([SourceRef(type="catalog", path=str(catalog))], catalog.parent)
    specs = [s for s in discovery.services if s.slug == "mysql"]
    manifest = Manifest(services={"mysql": ServiceEntry(slug="mysql", replicas=3)})
    plan = builder.build(specs, manifest, registry)
    assert any("EADDRINUSE" in w for w in plan.warnings)


def test_queue_workers_are_scalable(catalog, registry):
    plan = plan_for(catalog, registry, ALL, **RESOLVED)
    queue = next(p for p in plan.programs if p.name.startswith("queue-"))
    assert queue.scalable
    assert queue.replicas_var.endswith("_REPLICAS")


def test_mount_override_is_honoured(catalog, registry):
    discovery = resolve.collect([SourceRef(type="catalog", path=str(catalog))], catalog.parent)
    specs = [s for s in discovery.services if s.slug == "mysql"]
    manifest = Manifest(
        services={"mysql": ServiceEntry(slug="mysql", mounts={"/var/lib/mysql": "copy"})}
    )
    plan = builder.build(specs, manifest, registry)
    mysql = plan.baked[0]
    assert all(m.mode is not MountMode.VOLUME for m in mysql.volumes) or not mysql.volumes


def test_env_prefixes_prefer_the_short_name(catalog, registry):
    plan = plan_for(catalog, registry, ALL, **RESOLVED)
    keys = {entry.key for entry in plan.env}
    # `laravel` is unique in the bundle, so it does not need the qualified slug.
    assert "LARAVEL_EXTERNAL_ACCESS" in keys
    # `nginx` appears twice, so those fall back to the full slug.
    assert "LARAVEL_NGINX_NGINX_EXTERNAL_ACCESS" in keys


def test_deferral_and_the_entrypoint_agree(catalog, registry):
    # If the planner defers a program but the renderer emits a single-phase entrypoint,
    # that program is never started at all.
    plan = plan_for(catalog, registry, ALL, **RESOLVED)
    assert plan.needs_init
    assert plan.deferred
    for program in plan.programs:
        assert program.autostart or plan.needs_init


def test_post_init_only_service_still_defers(catalog, registry):
    # nginx has no entrypoint of its own, only post_init that installs its config; it
    # must not start before that has run.
    plan = plan_for(catalog, registry, {"vue_nginx_vite_nginx", "mysql"}, **RESOLVED)
    nginx = next(p for p in plan.programs if p.name == "nginx")
    assert not nginx.autostart
    assert "nginx" in plan.deferred


# -- binds ------------------------------------------------------------------


def _bind_plan(catalog, registry, tmp_path, binds):
    return plan_for(
        catalog, registry, ALL, **RESOLVED,
        binds=Manifest.from_dict({"binds": binds}).binds,
        path=tmp_path / "docker-bundle.yml",
    )


def test_a_shipped_directory_becomes_a_directory_bind(catalog, registry, tmp_path):
    (tmp_path / "seed").mkdir()
    (tmp_path / "seed" / "dictionary.json").write_text("{}")

    plan = _bind_plan(catalog, registry, tmp_path, {"config": {"path": "/etc/app", "ship": "seed"}})

    [bind] = plan.binds
    assert (bind.target, bind.host, bind.env) == ("/etc/app", "./config", "CONFIG_DIR")
    assert not bind.is_file
    assert bind.source == (tmp_path / "seed").resolve()


def test_a_shipped_file_becomes_a_file_bind(catalog, registry, tmp_path):
    (tmp_path / "hosts.json").write_text("[]")

    plan = _bind_plan(
        catalog, registry, tmp_path,
        {"hosts": {"path": "/etc/app/hosts.json", "host": "./hosts.json", "ship": "hosts.json"}},
    )

    assert plan.binds[0].is_file
    assert plan.binds[0].env == "HOSTS_FILE"


def test_a_missing_ship_blocks_generation(catalog, registry, tmp_path):
    with pytest.raises(PlanError, match="does not exist"):
        _bind_plan(catalog, registry, tmp_path, {"config": {"path": "/etc/app", "ship": "nope"}})


def test_a_bind_over_a_service_volume_blocks_generation(catalog, registry, tmp_path):
    with pytest.raises(PlanError, match="overlaps volume mysql_data"):
        _bind_plan(catalog, registry, tmp_path, {"mysql": "/var/lib/mysql"})


def test_module_binds_share_the_data_root_variable(catalog, registry, tmp_path):
    (tmp_path / "seed").mkdir()
    raw = {
        "name": "shop",
        "module": {"data": "data", "hooks": "/etc/toolkit"},
        "binds": {
            "config": {"path": "/etc/app", "ship": "seed", "seed": True},
            "keys": {"path": "/etc/keys", "host": "./keys"},
        },
    }
    manifest = Manifest.from_dict(raw)
    plan = plan_for(
        catalog, registry, ALL, **RESOLVED,
        binds=manifest.binds, module=manifest.module, path=tmp_path / "docker-bundle.yml",
    )

    config, keys = plan.binds
    assert (config.root_env, config.env, config.seed) == ("TEST_DATA", "TEST_DATA", True)
    assert config.source_expr == "./${TEST_DATA:-data}/config"
    assert (keys.root_env, keys.env) == ("", "KEYS_DIR")
    assert plan.module.hooks_host == "hooks/test"


def test_a_seed_that_is_a_file_blocks_generation(catalog, registry, tmp_path):
    (tmp_path / "hosts.json").write_text("[]")
    with pytest.raises(PlanError, match="seed needs ship to be a directory"):
        _bind_plan(
            catalog, registry, tmp_path,
            {"hosts": {"path": "/etc/hosts.json", "ship": "hosts.json", "seed": True}},
        )


def test_a_bind_over_baked_code_warns(catalog, registry, tmp_path):
    plan = _bind_plan(catalog, registry, tmp_path, {"code": "/var/www/laravel_nginx_laravel"})
    assert any("binds.code" in w and "hides it" in w for w in plan.warnings)


# -- cron -------------------------------------------------------------------


def _cron(plan):
    return [program for program in plan.programs if program.name == "cron"]


def test_a_baked_crontab_brings_the_cron_daemon(catalog, registry):
    plan = plan_for(catalog, registry, ALL, **RESOLVED)

    [cron] = _cron(plan)
    # It runs jobs against the application, so it waits for init like the application.
    assert not cron.autostart
    assert plan.install["debian"].count("cron") == 1
    laravel = next(s for s in plan.baked if s.spec.slug == "laravel_nginx_laravel")
    assert cron in laravel.programs
    # nginx depends on laravel, but nothing waits for cron: it must not hold nginx back.
    nginx = next(p for p in plan.programs if p.name == "nginx")
    assert nginx.priority < cron.priority


def test_several_crontabs_share_one_daemon(catalog, registry):
    shutil.copytree(catalog / "laravel-nginx", catalog / "laravel-two")
    plan = plan_for(catalog, registry, {"laravel_nginx_laravel", "laravel_two_laravel"})

    crontabs = [
        copy.target
        for service in plan.baked
        for copy in service.copies
        if copy.target.startswith("/etc/cron.d/")
    ]
    assert len(crontabs) == 2
    assert len(_cron(plan)) == 1


def test_no_crontab_no_cron(catalog, registry):
    (catalog / "laravel-nginx" / "crontab").unlink()
    plan = plan_for(catalog, registry, ALL, **RESOLVED)

    assert not _cron(plan)
    assert "cron" not in plan.install.get("debian", [])


def test_a_recipe_declaring_cron_itself_keeps_its_own(catalog, registry):
    laravel = registry.recipes["laravel"]
    manual = ProgramRule(name="cron", command="cron -f", priority=70, scalable=False)
    registry.recipes["laravel"] = dataclasses.replace(
        laravel, programs=[*laravel.programs, manual]
    )
    plan = plan_for(catalog, registry, ALL, **RESOLVED)

    assert len(_cron(plan)) == 1
    assert any("declares program 'cron' itself" in w for w in plan.warnings)


def test_a_crontab_bind_brings_the_cron_daemon(catalog, registry, tmp_path):
    (catalog / "laravel-nginx" / "crontab").unlink()
    plan = _bind_plan(catalog, registry, tmp_path, {"schedule": "/etc/cron.d"})

    assert len(_cron(plan)) == 1


def test_a_closed_port_takes_its_variable_out_of_the_env(catalog, registry):
    # publish: none leaves nothing reading ${EXTERNAL_ACCESS}; it must not be asked of the
    # deployment, nor conflict with the same-named variable of the services still published.
    discovery = resolve.collect([SourceRef(type="catalog", path=str(catalog))], catalog.parent)
    slugs = {"laravel_nginx_nginx", "vue_nginx_vite_nginx"}
    specs = [spec for spec in discovery.services if spec.slug in slugs]
    closed = next(spec for spec in specs if spec.slug == "vue_nginx_vite_nginx")
    published = next(spec for spec in specs if spec.slug == "laravel_nginx_nginx")
    assert closed.ports and "EXTERNAL_ACCESS" in {var.key for var in closed.env_vars}

    manifest = Manifest(
        name="test",
        services={
            published.slug: ServiceEntry(slug=published.slug),
            closed.slug: ServiceEntry(slug=closed.slug, publish={port.original: "none" for port in closed.ports}),
        },
        env={},
    )
    plan = builder.build(specs, manifest, registry)
    assert [entry.value for entry in plan.env if entry.key == "EXTERNAL_ACCESS"] == [
        next(var.value for var in published.env_vars if var.key == "EXTERNAL_ACCESS")
    ]


# -- gpu --------------------------------------------------------------------


def test_gpu_is_switched_by_gpu_in_a_standalone_bundle(catalog, registry):
    plan = plan_for(catalog, registry, ALL, **RESOLVED, gpu=Manifest.from_dict({"gpu": "wsl"}).gpu)

    assert (plan.gpu.env, plan.gpu.default) == ("GPU", "off")
    assert plan.gpu.modes["wsl"].devices == ["/dev/dxg"]
    assert plan.gpu.service("test", "wsl") == "test-gpu-wsl"


def test_no_gpu_section_plans_no_gpu(catalog, registry):
    assert plan_for(catalog, registry, ALL, **RESOLVED).gpu is None


def test_a_module_names_its_own_gpu_key(catalog, registry, tmp_path):
    manifest = Manifest.from_dict({"module": {"data": "data"}, "gpu": ["wsl"]})
    plan = plan_for(
        catalog, registry, ALL, **RESOLVED, module=manifest.module, gpu=manifest.gpu,
        path=tmp_path / "docker-bundle.yml",
    )
    # Modules share the including build's .env; one GPU key would switch all of them.
    assert plan.gpu.env == "TEST_GPU"


def test_a_gpu_key_a_service_already_uses_blocks_generation(catalog, registry):
    gpu = Manifest.from_dict({"gpu": {"modes": ["wsl"], "env": "DB_HOST"}}).gpu
    with pytest.raises(PlanError, match="DB_HOST is already a key"):
        plan_for(catalog, registry, ALL, **RESOLVED, gpu=gpu)


def test_a_gpu_mount_over_a_service_volume_blocks_generation(catalog, registry):
    gpu = Manifest.from_dict({"gpu": {"modes": {"x": {"volumes": ["/x:/var/lib/mysql"]}}}}).gpu
    with pytest.raises(PlanError, match="gpu.modes.x: /var/lib/mysql overlaps volume mysql_data"):
        plan_for(catalog, registry, ALL, **RESOLVED, gpu=gpu)
