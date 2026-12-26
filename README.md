# yyyywaiwai Repo

English | [日本語](README.ja.md)

APT repository for jailbreak tweaks, served from GitHub Pages at **https://repo.yyyywaiwai.com/**.

Open https://repo.yyyywaiwai.com/ on the device to add the source to Sileo or Zebra.

## How a release gets here

1. A tweak repository pushes a tag such as `v1.0.0`. Its own CI builds the `.deb` and attaches it to the GitHub release of that tag.
2. The tweak's workflow calls [`request-publish.yml`](.github/workflows/request-publish.yml), which sends a `repository_dispatch` (`publish-release`) to this repository.
3. [`publish.yml`](.github/workflows/publish.yml) downloads the `.deb` assets of that release, checks them against the asset digest and any `<name>.deb.sha256` asset, checks that the package is registered for that source repository, commits the file to `debs/` and the release notes to `packages/<id>/releases/`, then rebuilds and deploys the site.

A scheduled sync (every 3 hours) imports the latest release of every registered source that has not been imported yet, so a missed dispatch is picked up later. GitHub disables scheduled workflows in a repository with no activity for 60 days; re-enable it from the Actions tab if needed.

A published version is never replaced: importing a different file with the same package, version and architecture fails unless `force` is set. Only the newest `keep_versions` files per package and architecture stay in `debs/` (see [`repo.toml`](repo.toml)); the changelog of older versions stays.

## Layout

| Path | Contents |
| --- | --- |
| `repo.toml` | Repository name, URL, accepted architectures, number of versions kept |
| `packages/<id>/package.toml` | Source repository allowed to publish the package, and how it is presented (tagline, description and screenshots in English and Japanese, icon, banner, changelog files) |
| `packages/<id>/releases/*.json` | Written on import: source, tag, date, release notes and files of each version |
| `debs/<id>/*.deb` | Written on import: the published packages |
| `site/` | Static files: stylesheet, script, icons |
| `worker/` | Cloudflare Worker and D1 schema for per-package download counts |
| `scripts/jbrepo.py` | `build`, `og`, `ingest`, `sync` and `add` |

`build` generates `Packages` (plain, `.gz`, `.bz2`, `.xz`, `.zst`), `Release`, `sileo-featured.json`, the home page, and for each package an HTML depiction (`depictions/<id>/`) and a Sileo native depiction (`debs/<id>/sileo.json`). The old path `depictions/<id>/sileo.json` stays available for cached indexes.

`og` draws, with Chrome, the pictures shown when a link is shared (`packages/<id>/og.png` and `site/og.png`). For a package without one, the build draws it when Chrome is available and otherwise uses the banner or the icon.

## Download counts

The web list, package pages and Sileo's Details and 日本語 tabs show totals since December 26, 2026, across all versions and architectures of each package ID. Packages missing from the [JSON totals](https://repo.yyyywaiwai.com/debs/downloads.json) start at zero.

Refresh sources in Sileo to pick up the new `SileoDepiction` URL. The Worker reads the package total when Sileo requests its depiction. The static preview and the fallback served when D1 is unavailable show “—” instead of a count.

Each GET served by this repo for a whole `.deb` (200 or a full-range 206) counts once, including repeat downloads from clients such as Sileo and Zebra. This measures responses, not completed transfers or installations. Page views, HEAD requests, partial chunks and direct GitHub Release downloads do not count.

Cloudflare proxies `repo.yyyywaiwai.com` and routes only `/debs/*` to the Worker. A cache rule bypasses the Cloudflare cache for `/Release` and `/Packages*` on this host to keep the APT indexes and their checksums in sync across deployments.

The D1 database `jbrepo-downloads` stores only package IDs and totals. Apply [schema.sql](worker/schema.sql) once to initialize it. To update the Worker, run `npm ci && npm test && npm run deploy` in `worker/`. Adding or updating packages does not require a Worker deployment.

## Adding a tweak

1. Create `packages/<package id>/package.toml` with `source = "<owner>/<repo>"`, and add the icon, banner and screenshots it refers to. [`com.yyyywaiwai.airquick`](packages/com.yyyywaiwai.airquick/package.toml) is a complete example.
2. In the tweak repository, add a CI workflow. A plain Theos project can use [`theos-package.yml`](.github/workflows/theos-package.yml), which builds the package, and on a tag `v<Version>` creates the GitHub release and asks this repository to import it; the comment at the top of that file is the whole `ci.yml` to copy. A project with its own build instead makes its tag workflow attach the `.deb` (optionally with a `.deb.sha256`) to the GitHub release, then adds a job after it:

   ```yaml
   jbrepo:
     needs: release
     uses: yyyywaiwai/yyyywaiwai-jbrepo/.github/workflows/request-publish.yml@main
     secrets:
       token: ${{ secrets.JBREPO_DISPATCH_TOKEN }}
   ```

3. Add the secret `JBREPO_DISPATCH_TOKEN` to the tweak repository: a fine-grained personal access token whose repository access is only `yyyywaiwai/yyyywaiwai-jbrepo`, with **Contents: Read and write**. Without it, releases are still imported by the scheduled sync.

To import a release that already exists, run **Actions → Publish → Run workflow** with the source repository and tag, or locally:

```sh
python3 scripts/jbrepo.py ingest --source yyyywaiwai/AirQuickTweak --tag v1.0.0
git add debs packages && git commit -m "publish: ..." && git push
```

Packages that are not built on GitHub can be added with `python3 scripts/jbrepo.py add path/to/package.deb`.

## Local preview

```sh
python3 scripts/jbrepo.py build
python3 -m http.server -d _site 8000
```

Links inside the APT index and the Sileo depictions point to `url` in `repo.toml`; the HTML pages use relative links and work locally. Append `?lang=en` or `?lang=ja` to a page URL to choose the language.

Requires Python 3.11 or later and `dpkg-deb`; `ingest` and `sync` also need an authenticated `gh`.

## License

The code of this repository (`scripts/`, `.github/`, `site/`, `worker/` and the configuration files) is released under the [MIT License](LICENSE). It does not cover:

- the packages in `debs/`, which are distributed under the licenses of their own projects;
- `packages/`, the descriptions, icons, screenshots and preview pictures of each package, which belong to that package's project;
- `site/icons/sileo.png` and `site/icons/zebra.png`, the app icons of Sileo and Zebra, which belong to those projects.
