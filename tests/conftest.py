"""Default assertion for every test: nothing deleted a whole sticker pack unless the test opted in."""
import pytest

from fakebot import FakeBot


def pytest_configure(config):
    config.addinivalue_line("markers", "allow_delete_set: this test may call deleteStickerSet")


@pytest.fixture(autouse=True)
def _no_delete_sticker_set(request):
    FakeBot.instances.clear()
    yield
    if request.node.get_closest_marker("allow_delete_set"):
        return
    for fake in FakeBot.instances:
        if not fake.allow_delete_set:
            assert not fake.delete_set_calls, f"unexpected DeleteStickerSet: {fake.delete_set_calls}"
