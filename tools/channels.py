#!/usr/bin/env python3
"""Манифест каналов прошивок и копия файлов для Pages из опубликованных релизов.

    python3 tools/channels.py build --releases releases.json --assets assets \
        --previous fw/manifest.json --site site --repo owner/name --pages-url https://…
    python3 tools/channels.py verify --manifest site/fw/manifest.json

Источник один — файлы опубликованных релизов; здесь ничего не собирается. Перед
копированием каждый файл сверяется с release.json из того же релиза, поэтому копия
на Pages либо совпадает с релизом байт в байт, либо не появляется вовсе.

Только стандартная библиотека: ставить в CI нечего.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import shutil
import sys
import time
import urllib.error
import urllib.request

SCHEMA = 1
TAG_PREFIX = "fw-v"
DESCRIPTION = "release.json"
# Pages раздаёт новую версию сайта не мгновенно, поэтому сверка ждёт её до 2 минут.
VERIFY_ATTEMPTS = 12
VERIFY_PAUSE_SEC = 10


class ChannelError(Exception):
    """Публиковать нельзя."""


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def read_release(tag: str, folder: pathlib.Path) -> dict:
    """Описание выпуска, все файлы которого на месте и совпали по размеру и SHA-256."""
    path = folder / DESCRIPTION
    if not path.is_file():
        raise ChannelError(f"{tag}: в релизе нет {DESCRIPTION}")
    release = json.loads(path.read_text(encoding="utf-8"))
    if release.get("schema") != SCHEMA:
        raise ChannelError(f"{tag}: незнакомая схема {DESCRIPTION}: {release.get('schema')!r}")
    if TAG_PREFIX + release["version"] != tag:
        raise ChannelError(f"{tag}: внутри версия {release['version']!r}")
    for image in release["images"]:
        name = image["file"]
        # Имя идёт в путь и в адрес, поэтому принимаем только голое имя файла.
        if pathlib.PurePosixPath(name).name != name:
            raise ChannelError(f"{tag}: недопустимое имя файла {name!r}")
        if not (folder / name).is_file():
            raise ChannelError(f"{tag}: нет файла {name}")
        data = (folder / name).read_bytes()
        if len(data) != image["size"] or sha256(data) != image["sha256"]:
            raise ChannelError(f"{tag}: {name} не совпал с {DESCRIPTION}")
    return release


def fingerprint(release: dict) -> tuple:
    return release["build"], tuple(sorted((i["file"], i["sha256"]) for i in release["images"]))


def check_frozen(releases: list[dict], previous: dict) -> None:
    """Выпущенная версия — навсегда те же байты: их могли уже поставить на устройства."""
    known = {r["version"]: fingerprint(r) for r in previous.get("channels", {}).values() if r}
    for release in releases:
        version = release["version"]
        if version in known and known[version] != fingerprint(release):
            raise ChannelError(f"{version}: файлы уже выпущенной версии изменились")


def with_urls(release: dict, repo: str, pages_url: str) -> dict:
    """Адреса в порядке перебора: сначала релиз, запасным — Pages."""
    version = release["version"]
    images = []
    for image in release["images"]:
        name = image["file"]
        images.append({**image, "urls": [
            f"https://github.com/{repo}/releases/download/{TAG_PREFIX}{version}/{name}",
            f"{pages_url}/fw/{version}/{name}"]})
    return {**release, "images": images}


def make_manifest(published: list[tuple[dict, bool]], repo: str, pages_url: str,
                  revision: int) -> dict:
    """published — пары (выпуск, отмечен ли pre-release). Новее тот, у кого больше сборка."""
    builds = [release["build"] for release, _ in published]
    if len(set(builds)) != len(builds):
        raise ChannelError("у двух выпусков один номер сборки: неясно, какой новее")
    ordered = sorted(published, key=lambda item: item[0]["build"], reverse=True)
    stable = next((release for release, prerelease in ordered if not prerelease), None)
    beta = next((release for release, _ in ordered), None)
    return {"schema": SCHEMA, "revision": revision, "channels": {
        "stable": with_urls(stable, repo, pages_url) if stable else None,
        "beta": with_urls(beta, repo, pages_url) if beta else None}}


def build(args: argparse.Namespace) -> None:
    pages_url = args.pages_url.rstrip("/")
    listed = [r for r in json.loads(args.releases.read_text(encoding="utf-8"))
              if not r["draft"] and r["tag_name"].startswith(TAG_PREFIX)]
    published = [(read_release(r["tag_name"], args.assets / r["tag_name"]), r["prerelease"])
                 for r in listed]
    previous = {}
    if args.previous.is_file():
        previous = json.loads(args.previous.read_text(encoding="utf-8"))
    check_frozen([release for release, _ in published], previous)
    # Время, а не счётчик прогонов: он начался бы заново после переименования файла
    # workflow, и приложение сочло бы новые манифесты старыми.
    manifest = make_manifest(published, args.repo, pages_url, revision=int(time.time()))

    shutil.rmtree(args.site, ignore_errors=True)
    (args.site / "fw").mkdir(parents=True)
    for release, _ in published:
        folder = args.site / "fw" / release["version"]
        folder.mkdir()
        for name in [DESCRIPTION, *(image["file"] for image in release["images"])]:
            shutil.copyfile(args.assets / (TAG_PREFIX + release["version"]) / name, folder / name)
    text = json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
    (args.site / "fw" / "manifest.json").write_text(text, encoding="utf-8")
    print(text)


def download(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=30) as response:
        return response.read()


def verify(args: argparse.Namespace) -> None:
    """Скачать каждый образ по каждому адресу, как это сделает телефон, и сверить."""
    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    expected = {url: image["sha256"] for release in manifest["channels"].values() if release
                for image in release["images"] for url in image["urls"]}
    for url, digest in expected.items():
        for attempt in range(1, VERIFY_ATTEMPTS + 1):
            try:
                problem = None if sha256(download(url)) == digest else "другие байты"
            except (urllib.error.URLError, TimeoutError) as error:
                problem = str(error)
            if problem is None:
                print(f"совпало: {url}")
                break
            if attempt == VERIFY_ATTEMPTS:
                raise ChannelError(f"{url}: {problem}")
            time.sleep(VERIFY_PAUSE_SEC)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(required=True)
    cmd = commands.add_parser("build", help="собрать каталог сайта и манифест")
    cmd.add_argument("--releases", type=pathlib.Path, required=True, help="ответ API со списком")
    cmd.add_argument("--assets", type=pathlib.Path, required=True, help="файлы: <тег>/<имя>")
    cmd.add_argument("--previous", type=pathlib.Path, required=True, help="прошлый манифест")
    cmd.add_argument("--site", type=pathlib.Path, required=True)
    cmd.add_argument("--repo", required=True, help="владелец/имя")
    cmd.add_argument("--pages-url", required=True)
    cmd.set_defaults(run=build)
    cmd = commands.add_parser("verify", help="сверить оба адреса каждого образа")
    cmd.add_argument("--manifest", type=pathlib.Path, required=True)
    cmd.set_defaults(run=verify)
    args = parser.parse_args()
    try:
        args.run(args)
    except (OSError, ValueError, KeyError, ChannelError) as error:
        print(f"не опубликовано: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
