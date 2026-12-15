"""Level 4 harness: start a throwaway Home Assistant in Docker and drive it from outside.

Everything goes through Home Assistant's public HTTP API, the way the UI and an outside test
would: onboarding makes the test user and its token, config flows set up MQTT, the stand-in
charger and Headroom, and states and actions are read and called over REST
(https://developers.home-assistant.io/docs/api/rest/).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import requests

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
COMPOSE = HERE / "compose.yaml"
USERNAME = "level4"
PASSWORD = "level4-not-secret"  # A throwaway instance on 127.0.0.1 only.


class Instance:
    """One Home Assistant and Mosquitto, started from a fresh copy of config/."""

    def __init__(self, ha_version: str | None = None, ha_port: int = 18123, mqtt_port: int = 11883):
        self.ha_port = ha_port
        self.mqtt_port = mqtt_port
        self.base = f"http://127.0.0.1:{ha_port}"
        self.client_id = f"{self.base}/"
        self.config_dir = Path(tempfile.mkdtemp(prefix="headroom-level4-"))
        shutil.copytree(HERE / "config", self.config_dir, dirs_exist_ok=True)
        # The stand-in charger, with the simulator's charger, circuit and car inside it.
        standin = self.config_dir / "custom_components" / "easee"
        shutil.copytree(
            HERE / "standin" / "easee", standin, ignore=shutil.ignore_patterns("__pycache__")
        )
        (standin / "sim").mkdir()
        (standin / "sim" / "__init__.py").write_text('"""The simulator\'s Easee model."""\n')
        for name in ("car.py", "circuit.py", "easee.py"):
            shutil.copy(ROOT / "simulator" / name, standin / "sim" / name)
        self.env = {
            **os.environ,
            "HA_CONFIG_DIR": str(self.config_dir),
            "HA_PORT": str(ha_port),
            "MQTT_PORT": str(mqtt_port),
        }
        if ha_version:
            self.env["HA_VERSION"] = ha_version
        self.token: str | None = None
        self.session = requests.Session()

    # ------------------------------------------------------------------ containers

    def compose(self, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["docker", "compose", "-f", str(COMPOSE), *args],
            env=self.env,
            check=check,
            capture_output=True,
            text=True,
        )

    def start(self, timeout: float = 240) -> None:
        self.compose("up", "-d", "--wait")
        self.wait_ready(timeout)

    def restart(self, timeout: float = 240) -> None:
        """A real restart: the container stops and starts again."""
        self.compose("restart", "homeassistant")
        self.wait_ready(timeout)

    def stop(self) -> None:
        """Stop and remove the containers and the copied config folder."""
        # Home Assistant writes the folder as root: hand it back before removing it.
        self.compose(
            "exec",
            "-T",
            "homeassistant",
            "chown",
            "-R",
            f"{os.getuid()}:{os.getgid()}",
            "/config",
            check=False,
        )
        self.compose("down", "--volumes", "--remove-orphans", check=False)
        shutil.rmtree(self.config_dir, ignore_errors=True)

    def logs(self) -> str:
        return self.compose("logs", "--no-color", "homeassistant", check=False).stdout

    def wait_ready(self, timeout: float) -> None:
        """Wait until the API answers; with a token, until Home Assistant is running."""

        def ready() -> bool:
            if self.token is None:
                return self.session.get(f"{self.base}/api/onboarding", timeout=5).ok
            response = self.session.get(f"{self.base}/api/config", headers=self._auth(), timeout=5)
            return response.ok and response.json().get("state") == "RUNNING"

        wait_for(ready, timeout, "Home Assistant to answer", errors=(requests.RequestException,))

    # ------------------------------------------------------------------ user and token

    def onboard(self) -> None:
        """Make the test user through onboarding, and get its token (Testing.md open point)."""
        response = self.session.post(
            f"{self.base}/api/onboarding/users",
            json={
                "client_id": self.client_id,
                "name": "Level 4",
                "username": USERNAME,
                "password": PASSWORD,
                "language": "en",
            },
            timeout=10,
        )
        response.raise_for_status()
        tokens = self.session.post(
            f"{self.base}/auth/token",
            data={
                "grant_type": "authorization_code",
                "code": response.json()["auth_code"],
                "client_id": self.client_id,
            },
            timeout=10,
        )
        tokens.raise_for_status()
        self.token = tokens.json()["access_token"]
        # Finish onboarding, so the instance is like one a person set up.
        self.post("/api/onboarding/core_config")
        self.post("/api/onboarding/analytics")
        self.post(
            "/api/onboarding/integration",
            {"client_id": self.client_id, "redirect_uri": f"{self.base}/?auth_callback=1"},
        )

    def _auth(self) -> dict[str, str]:
        assert self.token, "onboard() first"
        return {"Authorization": f"Bearer {self.token}"}

    # ------------------------------------------------------------------ REST

    def get(self, path: str) -> Any:
        response = self.session.get(f"{self.base}{path}", headers=self._auth(), timeout=10)
        response.raise_for_status()
        return response.json()

    def post(self, path: str, body: dict[str, Any] | None = None) -> Any:
        response = self.session.post(
            f"{self.base}{path}", headers=self._auth(), json=body or {}, timeout=30
        )
        if not response.ok:
            raise AssertionError(f"POST {path}: {response.status_code} {response.text}")
        return response.json() if response.content else None

    def state(self, entity_id: str) -> dict[str, Any] | None:
        response = self.session.get(
            f"{self.base}/api/states/{entity_id}", headers=self._auth(), timeout=10
        )
        if response.status_code == 404:
            return None
        response.raise_for_status()
        result: dict[str, Any] = response.json()
        return result

    def states(self) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = self.get("/api/states")
        return result

    def call(self, domain: str, service: str, data: dict[str, Any] | None = None) -> Any:
        return self.post(f"/api/services/{domain}/{service}", data)

    def entries(self, domain: str) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = self.get(f"/api/config/config_entries/entry?domain={domain}")
        return result

    def setup_mqtt(self) -> None:
        """Connect Home Assistant to the Mosquitto container, through MQTT's config flow."""
        self.flow(
            "mqtt",
            {
                "broker": "mosquitto",
                "port": 1883,
                "protocol": "5",
                "other_settings": {
                    "set_client_cert": False,
                    "set_ca_cert": "off",
                    "tls_insecure": False,
                    "transport": "tcp",
                },
            },
        )

    # ------------------------------------------------------------------ config flows

    def flow(self, handler: str, *steps: dict[str, Any]) -> dict[str, Any]:
        """Run a config flow step by step, as the UI does. Returns the last result."""
        result = self.post("/api/config/config_entries/flow", {"handler": handler})
        return self._steps("/api/config/config_entries/flow", result, steps)

    def options_flow(self, entry_id: str, *steps: dict[str, Any]) -> Any:
        result = self.post("/api/config/config_entries/options/flow", {"handler": entry_id})
        return self._steps("/api/config/config_entries/options/flow", result, steps)

    def subentry_flow(self, entry_id: str, kind: str, *steps: dict[str, Any]) -> Any:
        result = self.post(
            "/api/config/config_entries/subentries/flow",
            {"handler": [entry_id, kind]},
        )
        return self._steps("/api/config/config_entries/subentries/flow", result, steps)

    def subentry_steps(self, form: dict[str, Any], *steps: dict[str, Any]) -> Any:
        """Go on with a subentry flow from a form ``subentry_flow`` returned."""
        return self._steps("/api/config/config_entries/subentries/flow", form, steps)

    def _steps(self, path: str, result: dict[str, Any], steps: tuple[dict[str, Any], ...]) -> Any:
        for user_input in steps:
            if result.get("type") not in ("form", "menu"):
                raise AssertionError(f"expected a form before {user_input}, got {result}")
            result = self.post(f"{path}/{result['flow_id']}", user_input)
            if result.get("errors"):
                raise AssertionError(f"form errors: {result['errors']}")
        return result


def wait_for(
    check: Callable[[], Any],
    timeout: float,
    what: str,
    interval: float = 0.5,
    errors: tuple[type[BaseException], ...] = (),
) -> Any:
    """Poll ``check`` until it returns something truthy; fail after ``timeout`` seconds."""
    deadline = time.monotonic() + timeout
    last: Any = None
    while True:
        try:
            last = check()
            if last:
                return last
        except errors as err:
            last = err
        if time.monotonic() > deadline:
            raise AssertionError(
                f"timed out after {timeout:.0f} s waiting for {what} (last: {last})"
            )
        time.sleep(interval)
