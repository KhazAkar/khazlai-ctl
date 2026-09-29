"""Read-only effective Valkey inspection (ADR 018).

Holds the session read lock, re-verifies recorded definitions and
active container ownership, and runs only the two approved queries
through the verified container ID. It never repairs, CONFIG SETs or
clears data.
"""

import json

from . import cache_config, host, lifecycle
from . import generation_archive as archive
from . import session_io as session
from .generation_store import verify_store
from .store_io import StoreError

_FAILURES = (OSError, archive.ArchiveError, host.HostError, StoreError)
_OUTPUT_LIMIT = 131072
_QUERY_TIMEOUT = 5


def _query(cid, env, *argv):
    command = [
        "podman",
        "--remote=false",
        "exec",
        cid,
        "valkey-cli",
        "--json",
        "-s",
        "/data/valkey.sock",
        *argv,
    ]
    rc, text = host.capture(
        command, env=env, timeout=_QUERY_TIMEOUT, output_limit=_OUTPUT_LIMIT
    )
    if rc != 0:
        return None, command
    try:
        return json.loads(text), command
    except ValueError:
        return None, command


def observe_cache(name):
    lifecycle._check_name(name)
    report = lifecycle._report("cache_status", name, False)
    report["observation_commands"] = []
    report["gateway_runtime_verified"] = False
    report["valkey_settings_verified"] = False
    try:
        runtime = host.runtime_directory()
        env = host.session_environment(runtime)
        with (
            session.session_handle(runtime, name) as state,
            lifecycle._observed_report(state, report),
        ):
            if state is None:
                return lifecycle._failed(report, name, "no session state")
            if state["pending"] is not None:
                return lifecycle._failed(
                    report, name, "pending recovery must be resolved first"
                )
            if not state["current"]:
                return lifecycle._failed(report, name, "no current selection")
            record = session.load_generation_record(state["root_fd"], state["current"])
            if record is None:
                return lifecycle._failed(
                    report, name, "current generation record missing"
                )
            bundle = session.recorded_bundle(record)
            report["generation_id"] = state["current"]
            report["previous_generation_id"] = state["previous"]
            session.verify_registration(runtime, name, bundle)
            caches = [s for s in bundle["services"] if s["component"] == "valkey"]
            if len(caches) != 1:
                return lifecycle._blocked(
                    report, name, "stack has no single managed cache"
                )
            cache_entry = caches[0]
            cache_record = next(
                s
                for s in bundle["resolved_setup"]["services"]
                if s["id"] == cache_entry["id"]
            )
            contract = next(
                s for s in bundle["services"] if s["component"] == "bifrost"
            ).get("cache_contract")
            report["cache_contract"] = contract
            rows = lifecycle._unit_rows(runtime, name, bundle, env, state["current"])
            row = next(r for r in rows if r["id"] == cache_entry["id"])
            if (
                not row["owned"]
                or row["load_state"] == "not-found"
                or row["active_state"] != "active"
            ):
                return lifecycle._failed(
                    report, name, "cache unit is not owned and active"
                )
            main_pid = row["main_pid"]
            containers = lifecycle._check_containers(
                runtime, name, bundle, env, rows, services={cache_entry["id"]}
            )
            cid = containers.get(cache_entry["id"])
            if cid is None:
                return lifecycle._failed(
                    report, name, "cache container ID could not be verified"
                )
            verified = verify_store(
                record["resolved_setup"],
                record["store_root"],
                renderer_versions=bundle["renderer_versions"],
            )
            if verified["status"] != "store_verified":
                return lifecycle._failed(report, name, "store verification failed")
            config, command = _query(
                cid,
                env,
                "CONFIG",
                "GET",
                "bind",
                "port",
                "protected-mode",
                "save",
                "appendonly",
                "dir",
                "maxmemory",
                "maxmemory-policy",
                "unixsocket",
                "unixsocketperm",
            )
            report["observation_commands"].append(command)
            if config is None:
                return lifecycle._failed(
                    report, name, "cache CONFIG GET returned invalid data"
                )
            if not isinstance(config, dict):
                return lifecycle._failed(
                    report, name, "cache CONFIG GET returned non-object data"
                )
            report["effective_settings"] = config
            if config != cache_config.valkey_expected_settings(cache_record):
                return lifecycle._failed(
                    report, name, "cache effective settings differ from declared"
                )
            modules, command = _query(cid, env, "MODULE", "LIST")
            report["observation_commands"].append(command)
            if modules is None:
                return lifecycle._failed(
                    report, name, "cache MODULE LIST returned invalid data"
                )
            if not isinstance(modules, list) or any(
                not isinstance(item, dict) for item in modules
            ):
                report["modules"] = modules
                return lifecycle._failed(
                    report,
                    name,
                    "cache MODULE LIST returned unexpected shape",
                )
            report["modules"] = modules
            declared = cache_record["settings"]["search_module"]
            if not any(
                isinstance(item, dict)
                and item.get("name") == "search"
                and item.get("path") == declared
                and item.get("args") == []
                for item in modules
            ):
                return lifecycle._failed(
                    report, name, "declared search module not loaded"
                )
            session.verify_registration(runtime, name, bundle)
            rows = lifecycle._unit_rows(runtime, name, bundle, env, state["current"])
            row = next(r for r in rows if r["id"] == cache_entry["id"])
            if (
                not row["owned"]
                or row["active_state"] != "active"
                or row["main_pid"] != main_pid
            ):
                return lifecycle._failed(
                    report, name, "cache unit changed during observation"
                )
            containers = lifecycle._check_containers(
                runtime, name, bundle, env, rows, services={cache_entry["id"]}
            )
            if containers.get(cache_entry["id"]) != cid:
                return lifecycle._failed(
                    report, name, "cache container changed during observation"
                )
            report["status"] = "observed"
            report["generation_id"] = state["current"]
            report["valkey_settings_verified"] = True
            return report
    except KeyboardInterrupt:
        return lifecycle._interrupted(report, name)
    except _FAILURES as exc:
        return lifecycle._failed(report, name, str(exc))
