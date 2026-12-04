"""Chromium regression for the upload checks. All TikTok URLs are intercepted."""
import asyncio
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from playwright.async_api import async_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from publisher import AutoPublisher, TikTokNavigationError  # noqa: E402
from store import PanelError, Store  # noqa: E402


MUSIC = """<div>
  <span>Проверка авторских прав на музыку</span>
  <button id="music" role="switch" aria-checked="true"
    onclick="this.setAttribute('aria-checked', 'false')">On</button>
</div>"""
CONTENT = """<div>
  <label for="content">Быстрая проверка контента</label>
  <input id="content" type="checkbox" checked hidden>
</div>"""
PAGE = """
<input id="cover" type="file" accept="image/*">
<input type="file" accept="video/mp4">
<textarea></textarea>
<script>fetch('/tiktokstudio/api/web/user');</script>
""" + MUSIC + CONTENT + """
<button id="comments" role="switch" aria-checked="true" aria-label="Комментарии">On</button>
<button data-e2e="post-button" onclick="fetch('/tiktok/web/project/post/v1', {method: 'POST', body: JSON.stringify([
  document.querySelector('#music')?.getAttribute('aria-checked'),
  document.querySelector('#content')?.checked,
  document.querySelector('#comments').getAttribute('aria-checked'),
  window.innerWidth,
  document.querySelector('#cover').files.length,
  document.querySelector('input[accept=\\'video/mp4\\']').files.length
])})">Опубликовать</button>
"""
BLOCK_ON_CHECKS = """
<script>
  const post = document.querySelector('[data-e2e="post-button"]');
  const updateAvailability = () => {
    post.disabled = document.querySelector('#music')?.getAttribute('aria-checked') === 'true'
      || document.querySelector('#content')?.checked === true;
  };
  new MutationObserver(updateAvailability).observe(document.body, {
    subtree: true, childList: true, attributes: true, attributeFilter: ['aria-checked']
  });
  document.addEventListener('change', updateAvailability);
  updateAvailability();
</script>
"""
BLOCKED_PAGE = PAGE + BLOCK_ON_CHECKS


async def run():
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        context = await browser.new_context()
        posts = []
        html = BLOCKED_PAGE
        response_delay = 0
        account_name = "fixture"
        navigations = []

        async def route_request(route):
            if route.request.url.endswith("/tiktokstudio/api/web/user"):
                await route.fulfill(json={
                    "userBaseInfo": {"UserProfile": {"UserBase": {"UniqId": account_name}}}
                })
            elif route.request.url.endswith("/api/v1/user/profile/upload/"):
                await route.fulfill(json={"status_code": 0, "user": {"unique_id": account_name}})
            elif route.request.method == "POST":
                posts.append(route.request.post_data_json)
                if response_delay:
                    await asyncio.sleep(response_delay)
                await route.fulfill(json={"status_code": 0, "data": {"item_id": "123"}})
            elif route.request.resource_type == "document":
                await route.fulfill(content_type="text/html; charset=utf-8", body=html)
            else:
                await route.abort()

        await context.route("**/*", route_request)

        async def navigate(page, url, fallback=None):
            navigations.append(url)
            await page.goto(url)

        sessions = SimpleNamespace(
            proxy_for=lambda _account_id: None,
            require_publication_profile_available=lambda _profile_id: None,
            close_profile=AsyncMock(),
            context=AsyncMock(return_value=context),
            navigate=navigate,
        )
        try:
            with tempfile.TemporaryDirectory() as work:
                publisher = AutoPublisher(Store(work), sessions)
                publisher.snapshot = AsyncMock()
                video = Path(work) / "fixture.mp4"
                video.write_bytes(b"fixture")
                item = {"id": 1, "account_id": 1, "name": video.name, "caption": ""}
                account = {"profile_id": "fixture", "username": "fixture"}
                with patch("publisher.random.uniform", return_value=0), patch("publisher.CONFIRM_WAIT", 4):
                    result = await publisher.publish(item, account, video)
                    assert result == ("published", "https://www.tiktok.com/@fixture/video/123")
                    assert posts == [["false", False, "true", 1440, 0, 1]], posts

                    html = PAGE.replace(MUSIC, "").replace(CONTENT, "")
                    assert await publisher.publish(item, account, video) == result
                    assert posts[-1] == [None, None, "true", 1440, 0, 1], posts

                    html = BLOCKED_PAGE.replace(MUSIC, "<div>Проверка авторских прав на музыку</div>")
                    assert await publisher.publish(item, account, video) == result
                    assert posts[-1] == [None, False, "true", 1440, 0, 1], posts

                    html = BLOCKED_PAGE.replace("this.setAttribute('aria-checked', 'false')", "this.remove()")
                    assert await publisher.publish(item, account, video) == result
                    assert posts[-1] == [None, False, "true", 1440, 0, 1], posts

                    html = BLOCKED_PAGE.replace('<button id="music" role="switch"', '<button disabled id="music" role="switch"')
                    try:
                        await publisher.publish(item, account, video)
                    except PanelError as error:
                        assert "Проверка авторских прав на музыку" in str(error), error
                    else:
                        raise AssertionError("A disabled, still-checked switch allowed publication")
                    assert len(posts) == 4

                    html = PAGE.replace(">Опубликовать</button>", ">Post now</button>")
                    response_delay = 0.6
                    assert await publisher.publish(item, account, video) == result
                    assert len(posts) == 5

                    html = PAGE + """
                        <div id="confirm-modal" role="dialog" hidden><button>Post now</button></div>
                        <script>
                          const submitButton = document.querySelector('[data-e2e="post-button"]');
                          const dialog = document.querySelector('#confirm-modal');
                          const send = submitButton.onclick;
                          submitButton.onclick = () => { dialog.hidden = false; };
                          dialog.querySelector('button').onclick = () => { dialog.hidden = true; send(); };
                        </script>"""
                    assert await publisher.publish(item, account, video) == result
                    assert len(posts) == 6

                    account_name = "another_account"
                    assert await publisher.publish(item, account, video) == ("mismatch", "another_account")
                    assert len(posts) == 6

                    account_name = "fixture"
                    html = BLOCKED_PAGE.replace(
                        "this.setAttribute('aria-checked', 'false')",
                        "document.querySelector('#stop-check').hidden = false",
                    ) + """
                    <div id="stop-check" hidden>
                      <h2>Stop copyright checking?</h2>
                      <button>Cancel</button>
                      <button onclick="this.parentElement.hidden = true;
                        document.querySelector('#music').setAttribute('aria-checked', 'false')">Stop</button>
                    </div>"""
                    assert await publisher.publish(item, account, video) == result
                    assert len(posts) == 7 and posts[-1][:3] == ["false", False, "true"]

                    html = PAGE
                    assert await publisher.publish(item, account, video) == result
                    assert len(posts) == 8 and posts[-1][:3] == ["true", True, "true"]

                    html = PAGE + BLOCK_ON_CHECKS.replace(" || document.querySelector('#content')?.checked === true", "")
                    assert await publisher.publish(item, account, video) == result
                    assert len(posts) == 9 and posts[-1][:3] == ["false", True, "true"]

                    html = PAGE.replace("/tiktokstudio/api/web/user", "/api/v1/user/profile/upload/")
                    assert await publisher.publish(item, account, video) == result
                    assert len(posts) == 10

                    html = PAGE.replace("<script>fetch('/tiktokstudio/api/web/user');</script>", "")
                    with patch("publisher.STUDIO_IDENTITY_WAIT", 0.1):
                        try:
                            await publisher.publish(item, account, video)
                        except TikTokNavigationError as error:
                            assert error.http_status == 408 and error.temporary
                        else:
                            raise AssertionError("Identity timeout did not defer publication")
                    assert len(posts) == 10

                    html = PAGE + """
                        <div role="dialog">
                          <h2>Unrelated prompt</h2>
                          <button onclick="document.querySelector('#comments').setAttribute('aria-checked', 'false')">
                            Cancel
                          </button>
                        </div>
                        <div id="content-check-prompt" hidden>
                          <header><h2>Turn on automatic content checks?</h2></header>
                          <label><input type="checkbox" checked>Music copyright check</label>
                          <label><input type="checkbox" checked>Content check lite</label>
                          <footer>
                            <button id="cancel-content-prompt">Cancel</button>
                            <button onclick="document.querySelector('#comments').setAttribute('aria-checked', 'false')">
                              Turn on
                            </button>
                          </footer>
                        </div>
                        <div id="upload-hint" hidden><button>Got it</button></div>
                        <script>
                          const post = document.querySelector('[data-e2e="post-button"]');
                          const prompt = document.querySelector('#content-check-prompt');
                          const hint = document.querySelector('#upload-hint');
                          post.hidden = true;
                          document.querySelector('input[accept="video/mp4"]').addEventListener('change', () => {
                            setTimeout(() => { prompt.hidden = false; }, 450);
                          });
                          document.querySelector('#cancel-content-prompt').onclick = () => {
                            prompt.hidden = true;
                            setTimeout(() => { hint.hidden = false; }, 250);
                          };
                          hint.querySelector('button').onclick = () => {
                            hint.hidden = true;
                            post.hidden = false;
                          };
                        </script>"""
                    with patch("publisher.POST_BUTTON_WAIT", 3000):
                        assert await publisher.publish(item, account, video) == result
                    assert len(posts) == 11 and posts[-1][:3] == ["true", True, "true"]

                    html = PAGE.replace(
                        '<input type="file" accept="video/mp4">', '<div id="upload-input"></div>'
                    ).replace("<script>fetch('/tiktokstudio/api/web/user');</script>", "") + """
                        <div id="welcome" role="dialog" aria-modal="true">
                          <h2>Welcome to TikTok Studio</h2>
                          <button aria-label="Close">×</button>
                        </div>
                        <div id="tour" role="dialog" aria-modal="true" hidden>
                          <h2>Take a tour</h2>
                          <button>Not now</button>
                        </div>
                        <script>
                          const welcome = document.querySelector('#welcome');
                          const tour = document.querySelector('#tour');
                          welcome.querySelector('button').onclick = () => {
                            welcome.hidden = true;
                            tour.hidden = false;
                          };
                          tour.querySelector('button').onclick = () => {
                            tour.hidden = true;
                            document.querySelector('#upload-input').innerHTML =
                              '<input type="file" accept="video/mp4">';
                            fetch('/tiktokstudio/api/web/user');
                          };
                        </script>"""
                    assert await publisher.publish(item, account, video) == result
                    assert len(posts) == 12 and posts[-1] == ["true", True, "true", 1440, 0, 1]

                    html = PAGE + """
                        <div role="dialog" aria-modal="true">
                          <h2>Verify that you are human</h2>
                          <button onclick="fetch('/bypass', {method: 'POST', body: '[]'})">Skip</button>
                        </div>"""
                    status, reason = await publisher.publish(item, account, video)
                    assert status == "unchecked" and "проверки безопасности" in reason
                    assert len(posts) == 12

                    html = PAGE + """
                        <div role="dialog" aria-modal="true">
                          <h2>Action required</h2>
                          <button onclick="fetch('/unexpected', {method: 'POST', body: '[]'})">Continue</button>
                        </div>"""
                    try:
                        await publisher.publish(item, account, video)
                    except PanelError as error:
                        assert "требует ручного действия" in str(error), error
                    else:
                        raise AssertionError("An unknown modal requiring confirmation was skipped")
                    assert len(posts) == 12
                    html = '<nav><button>Опубликовать</button></nav>' + PAGE + """
                        <dialog id="native-confirm"><button>Post now</button></dialog>
                        <script>
                          const submit = document.querySelector('[data-e2e="post-button"]');
                          const confirmation = document.querySelector('#native-confirm');
                          const send = submit.onclick;
                          submit.onclick = () => confirmation.showModal();
                          confirmation.querySelector('button').onclick = () => { confirmation.close(); send(); };
                        </script>"""
                    assert await publisher.publish(item, account, video) == result
                    assert len(posts) == 13
                    assert all("/tiktokstudio/upload" in url for url in navigations)

                page = await context.new_page()
                await page.set_content(
                    '<button role="switch" aria-label="Quick content check" aria-checked="false" '
                    'onclick="this.setAttribute(\'aria-checked\', \'true\')">Off</button>'
                )
                await publisher.disable_upload_checks(page, wait_for_section=False)
                assert await page.get_by_role("switch").get_attribute("aria-checked") == "false"
                await page.set_content('<button role="switch" aria-label="Комментарии" aria-checked="true">On</button>')
                await publisher.disable_upload_checks(page, wait_for_section=False)
                assert await page.get_by_role("switch").get_attribute("aria-checked") == "true"
        finally:
            await browser.close()


if __name__ == "__main__":
    asyncio.run(run())
    print("Upload checks regression passed")
