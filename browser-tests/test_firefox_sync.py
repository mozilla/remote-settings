import os

import pytest
import requests
from selenium import webdriver
from selenium.webdriver.firefox.options import Options
from selenium.webdriver.firefox.service import Service

from .conftest import Auth


# -- BEGIN Webdriver code imported from Telescope
# https://github.com/mozilla-services/telescope/blob/20e8179cb453a4e2d8dd354a0c60aa489a6a8d9f/checks/remotesettings/firefox_sync.py

FIREFOX_BINARY_PATH = os.getenv("FIREFOX_BINARY_PATH")
GECKODRIVER_BINARY_PATH = os.getenv("GECKODRIVER_BINARY_PATH")

# Scripts are executed in the privileged (chrome) context of the browser.
JS_SYNC_SCRIPT = """
const resolve = arguments[arguments.length - 1];
const [names] = arguments;
const { RemoteSettings } = ChromeUtils.importESModule(
  "resource://services-settings/remote-settings.sys.mjs"
);
(async () => {
  let error = null;
  try {
    // Register clients, so that their collections are synchronized.
    names.forEach(name => RemoteSettings(name));
    await RemoteSettings.pollChanges({ trigger: "manual" });
  } catch (e) {
    error = `${e.name}: ${e.message}`;
  }
  let inspect = null;
  try {
    inspect = await RemoteSettings.inspect();
  } catch (e) {
    error = error || `${e.name}: ${e.message}`;
  }
  resolve({ ok: error === null, error, inspect });
})();
"""

RUST_SYNC_SCRIPT = """
const resolve = arguments[arguments.length - 1];
const [names] = arguments;
const { SharedRemoteSettingsService } = ChromeUtils.importESModule(
  "resource://gre/modules/RustSharedRemoteSettingsService.sys.mjs"
);
(async () => {
  try {
    const service = SharedRemoteSettingsService.rustService();
    const clients = {};
    for (const name of names) {
      clients[name] = await service.makeClient(name);
    }
    // Synchronizes our clients, and those created by Firefox itself.
    const synced = await service.sync();
    const collections = {};
    for (const name of synced) {
      const client = clients[name] ?? (await service.makeClient(name));
      const records = await client.getRecords(false);
      collections[name] = {
        lastModified: await client.getLastModifiedTimestamp(),
        records: records?.length ?? null,
      };
    }
    const missing = names.filter(name => !synced.includes(name));
    const error = missing.length ? `Not synchronized: ${missing.join(", ")}` : null;
    resolve({ ok: error === null, error, synced, collections });
  } catch (e) {
    resolve({ ok: false, error: `${e.name}: ${e.message}` });
  }
})();
"""

SCRIPTS = {"js": JS_SYNC_SCRIPT, "rust": RUST_SYNC_SCRIPT}


def sync_from_browser(
    server: str, script: str, args: list, timeout_seconds: int
) -> dict:
    options = Options()
    options.binary_location = FIREFOX_BINARY_PATH
    options.add_argument("-headless")
    options.set_preference("services.settings.server", server)
    options.set_preference("services.settings.loglevel", "debug")
    service = Service(
        executable_path=GECKODRIVER_BINARY_PATH,
        env={
            **os.environ,
            # Allow executing scripts in the privileged (chrome) context.
            "MOZ_REMOTE_ALLOW_SYSTEM_ACCESS": "1",
            # Allow overriding the server URL in release builds.
            "MOZ_REMOTE_SETTINGS_DEVTOOLS": "1",
        },
    )
    driver = webdriver.Firefox(options=options, service=service)
    try:
        driver.set_script_timeout(timeout_seconds)
        with driver.context(driver.CONTEXT_CHROME):
            result = driver.execute_async_script(script, *args)
        ffx_version = driver.capabilities.get("browserVersion")
        build_id = driver.capabilities.get("moz:buildID")
        return {
            **result,
            "firefox": f"{ffx_version} ({build_id})",
            "geckodriver": driver.capabilities.get("moz:geckodriverVersion"),
        }
    finally:
        driver.quit()


# -- END Webdriver code imported from Telescope


@pytest.mark.readonly
@pytest.mark.skipif(
    not (FIREFOX_BINARY_PATH and GECKODRIVER_BINARY_PATH),
    reason="FIREFOX_BINARY_PATH and GECKODRIVER_BINARY_PATH must be set",
)
@pytest.mark.parametrize("client", ["js", "rust"])
def test_firefox_sync(
    git_reader_server: str, setup_auth: Auth | None, client: str
) -> None:
    is_promotion_gating_test = not setup_auth
    if is_promotion_gating_test and client == "js":
        # The cert root is picked from the server URL. In promotion gating tests
        # we use the origin URL which doesn't match any condition here:
        # https://searchfox.org/firefox-main/rev/c2d0c09e1/services/settings/Utils.sys.mjs#137-155
        # However, on the Rust client, even if signatures would be enabled, the nonprod root would be picked:
        # https://github.com/mozilla/application-services/blob/bd42ce23b88/components/remote_settings/src/client.rs#L459
        pytest.skip("Skip tests because JS client cannot guess cert root identifier.")

    resp = requests.get(
        f"{git_reader_server}/buckets/monitor/collections/changes/changeset",
        params={"_expected": 0},
    )
    resp.raise_for_status()
    names = [c["collection"] for c in resp.json()["changes"] if c["bucket"] == "main"]
    assert names, "No collection published in `main` bucket"

    result = sync_from_browser(
        git_reader_server, SCRIPTS[client], [names], timeout_seconds=60
    )

    assert result["ok"], result
