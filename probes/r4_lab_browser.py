"""Exercise the formal Lab from the browser using real PG, Worker and local Ollama."""

from contextlib import ExitStack, contextmanager
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys

import httpx
from playwright.sync_api import expect, sync_playwright

from browser import sign_in
from t23_t25b_real_worker_e2e import wait_health


@contextmanager
def process(command, log, env):
    with log.open("w") as output:
        child = subprocess.Popen(command, env=env, stdout=output, stderr=subprocess.STDOUT)
        try:
            yield child
        finally:
            child.terminate()
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()


def main():
    output = Path(sys.argv[1])
    output.mkdir(parents=True, exist_ok=True)
    source_task = sys.argv[2]
    merchant, buyer = secrets.token_urlsafe(), secrets.token_urlsafe()
    env = os.environ | {"CARTREMEDY_MERCHANT_TOKEN": merchant, "CARTREMEDY_SHOPPER_TOKEN": buyer}
    base = "http://127.0.0.1:20830"
    entry = [sys.executable, "-m", "cartremedy"]
    with ExitStack() as stack:
        stack.enter_context(process([*entry, "serve", "--storage", "postgres", "--external-worker"],
                                    output / "api.log", env))
        stack.enter_context(process([*entry, "worker", "--worker-id", "lab-browser", "--lease-ttl", "8"],
                                    output / "worker.log", env))
        stack.enter_context(process(["bash", "apps/web.sh", "start-merchant"], output / "web.log", env))
        wait_health(base)
        headers = {"Authorization": f"Bearer {merchant}"}
        with sync_playwright() as playwright, httpx.Client(base_url=base, headers=headers, trust_env=False) as api:
            chromium = os.environ.get("CARTREMEDY_CHROMIUM")
            browser = playwright.chromium.launch(executable_path=chromium) if chromium else playwright.chromium.launch()
            page = browser.new_page(viewport={"width": 1440, "height": 1050})
            sign_in(page, "http://127.0.0.1:20832", merchant)
            page.get_by_role("button", name="Agent Lab").click()
            page.get_by_role("button", name="Browse tasks").click()
            page.get_by_role("combobox", name="Recent tasks").select_option(source_task)
            expect(page.get_by_text("Failure Analysis")).to_be_visible()
            page.get_by_role("button", name="Context Inspector").click()
            page.screenshot(path=output / "context.png", animations="disabled")
            page.get_by_role("button", name="Extract case").click()
            page.get_by_role("textbox", name="Independent inventory oracle").fill("AR-1002=3, AR-1003=17")
            page.get_by_role("button", name="Review and freeze").click()
            with page.expect_response(lambda response: response.url.endswith("/lab/experiments") and response.request.method == "POST") as response:
                page.get_by_role("button", name="Start two-strategy experiment").click()
            run = response.value.json()
            assert response.value.status == 202, run
            expect(page.get_by_text("2/2 samples", exact=False)).to_be_visible(timeout=220000)
            page.screenshot(path=output / "experiment.png", animations="disabled")
            page.get_by_role("button", name="Sample trace").first.click()
            page.screenshot(path=output / "sample.png", animations="disabled")
            page.get_by_role("button", name="Review", exact=True).click()
            page.get_by_role("textbox", name="Reason").fill("Review each strict outcome before promoting either compiler.")
            with page.expect_response(lambda reply: reply.url.endswith("/annotations")) as review:
                page.get_by_role("button", name="Save review").click()
            assert review.value.status == 201
            expect(page.get_by_text("Review each strict outcome", exact=False)).to_be_visible()
            page.screenshot(path=output / "review.png", animations="disabled")
            final = api.get(f"/lab/experiments/{run['id']}").raise_for_status().json()
            response = api.get(f"/lab/experiments/{run['id']}", headers={"Authorization": f"Bearer {buyer}"})
            assert response.status_code == 403
            assert len({sample["sandbox_id"] for sample in final["samples"]}) == 2
            assert len({sample["fixture_digest"] for sample in final["samples"]}) == 1
            assert all(sample["source_unchanged"] for sample in final["samples"])
            (output / "run.json").write_text(json.dumps(final, ensure_ascii=False, indent=2) + "\n")
            browser.close()


if __name__ == "__main__":
    main()
