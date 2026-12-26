# yyyywaiwai Repo

[English](README.md) | 日本語

脱獄 tweak を配布する APT リポジトリです。GitHub Pages から **https://repo.yyyywaiwai.com/** で公開しています。

端末で https://repo.yyyywaiwai.com/ を開くと、Sileo や Zebra にソースを追加できます。

## リリースが届くまで

1. tweak のリポジトリで `v1.0.0` のようなタグを push すると、そのリポジトリの CI が `.deb` をビルドし、タグの GitHub Release に添付します。
2. tweak 側のワークフローが [`request-publish.yml`](.github/workflows/request-publish.yml) を呼び、このリポジトリに `repository_dispatch`（`publish-release`）を送ります。
3. [`publish.yml`](.github/workflows/publish.yml) がそのリリースの `.deb` をダウンロードし、アセットの digest と `<name>.deb.sha256`（あれば）で照合します。パッケージがその送信元リポジトリに登録されていることを確かめてから、ファイルを `debs/` に、リリースノートを `packages/<id>/releases/` にコミットし、サイトを生成し直してデプロイします。

3 時間ごとの定期同期でも、登録済みの各送信元の最新リリースのうち未取り込みのものを取り込むため、dispatch が届かなかった場合も後から反映されます。GitHub は 60 日間動きのないリポジトリの定期実行を止めるので、止まった場合は Actions タブから有効に戻してください。

公開済みのバージョンは差し替えません。パッケージ・バージョン・アーキテクチャが同じで中身が違うファイルの取り込みは、`force` を指定しない限り失敗します。`debs/` に残すのはパッケージとアーキテクチャごとに新しい `keep_versions` 個までで（[`repo.toml`](repo.toml) を参照）、古いバージョンの変更履歴は残ります。

## 構成

| パス | 内容 |
| --- | --- |
| `repo.toml` | リポジトリ名、URL、受け付けるアーキテクチャ、残すバージョン数 |
| `packages/<id>/package.toml` | このパッケージを公開できる送信元リポジトリと、表示内容（英語・日本語のキャッチコピー・説明・スクリーンショット、アイコン、バナー、変更履歴ファイル） |
| `packages/<id>/releases/*.json` | 取り込み時に書き込み: 各バージョンの送信元、タグ、日付、リリースノート、ファイル |
| `debs/<id>/*.deb` | 取り込み時に書き込み: 公開中のパッケージ |
| `site/` | 静的ファイル: スタイルシート、スクリプト、アイコン |
| `worker/` | パッケージごとのダウンロード数を集計する Cloudflare Worker と D1 のテーブル定義 |
| `scripts/jbrepo.py` | `build`・`og`・`ingest`・`sync`・`add` |

`build` は `Packages`（無圧縮・`.gz`・`.bz2`・`.xz`・`.zst`）、`Release`、`sileo-featured.json`、トップページと、パッケージごとの HTML depiction（`depictions/<id>/`）と Sileo ネイティブ depiction（`debs/<id>/sileo.json`）を生成します。古いインデックス用に `depictions/<id>/sileo.json` も残します。

`og` は、リンクを共有したときに表示するプレビュー画像（`packages/<id>/og.png` と `site/og.png`）を Chrome で描きます。画像がないパッケージは、Chrome が使えればビルド時に描き、使えなければバナーかアイコンを使います。

## ダウンロード数

Web の一覧・詳細ページと Sileo のパッケージ詳細（「Details」「日本語」タブ）に、2026 年 12 月 26 日の計測開始以降の累計を表示します。バージョンやアーキテクチャが違っても、パッケージ ID が同じなら合算します。[集計結果（JSON）](https://repo.yyyywaiwai.com/debs/downloads.json) にまだないパッケージは 0 件です。

Sileo でソースを更新すると、新しい `SileoDepiction` の URL が反映されます。詳細の取得時に Worker がそのパッケージの累計を読み込みます。集計に接続できないときやローカルの静的プレビューでは、件数を「—」と表示します。

Sileo や Zebra などからの GET に対し、このリポジトリが `.deb` 全体を返す応答（200 または全範囲の 206）を 1 件と数えます。再ダウンロードも含みます。インストールの成否や端末への転送完了は判定しません。ページの閲覧、HEAD、ファイルの一部だけを返す応答、GitHub Releases からの直接ダウンロードは対象外です。

Cloudflare で `repo.yyyywaiwai.com` のプロキシを有効にし、`/debs/*` だけを Worker に通します。更新時に APT インデックスとチェックサムがずれないよう、同ホストの `/Release` と `/Packages*` は Cloudflare のキャッシュ対象から外します。

D1 の `jbrepo-downloads` に保存するのはパッケージ ID と累計だけです。初回は [schema.sql](worker/schema.sql) を適用します。Worker の更新は `worker/` で `npm ci && npm test && npm run deploy` を実行します。パッケージの追加や更新では Worker の再デプロイは不要です。

## tweak を追加する

1. `packages/<パッケージ ID>/package.toml` を作って `source = "<owner>/<repo>"` を書き、そこで指定するアイコン・バナー・スクリーンショットを置きます。[`com.yyyywaiwai.airquick`](packages/com.yyyywaiwai.airquick/package.toml) が一通りそろった例です。
2. tweak のリポジトリに CI のワークフローを追加します。Theos だけでビルドできるプロジェクトは [`theos-package.yml`](.github/workflows/theos-package.yml) を使えます。このワークフローはパッケージをビルドし、`v<Version>` のタグでは GitHub Release を作ってこのリポジトリに取り込みを依頼します。コピーする `ci.yml` の全文は、そのファイルの先頭のコメントにあります。独自のビルドを持つプロジェクトでは、タグのワークフローが `.deb`（必要なら `.deb.sha256` も）を GitHub Release に添付するようにし、その後に次のジョブを追加します。

   ```yaml
   jbrepo:
     needs: release
     uses: yyyywaiwai/yyyywaiwai-jbrepo/.github/workflows/request-publish.yml@main
     secrets:
       token: ${{ secrets.JBREPO_DISPATCH_TOKEN }}
   ```

3. tweak のリポジトリに Secret `JBREPO_DISPATCH_TOKEN` を登録します。Fine-grained personal access token で、Repository access を `yyyywaiwai/yyyywaiwai-jbrepo` だけにし、**Contents: Read and write** を付けたものです。未登録でも、リリースは定期同期で取り込まれます。

すでにあるリリースを取り込むには、**Actions → Publish → Run workflow** で送信元リポジトリとタグを指定して実行します。ローカルでは次のとおりです。

```sh
python3 scripts/jbrepo.py ingest --source yyyywaiwai/AirQuickTweak --tag v1.0.0
git add debs packages && git commit -m "publish: ..." && git push
```

GitHub でビルドしていないパッケージは `python3 scripts/jbrepo.py add path/to/package.deb` で追加できます。

## ローカルで確認する

```sh
python3 scripts/jbrepo.py build
python3 -m http.server -d _site 8000
```

APT インデックスと Sileo depiction 内のリンクは `repo.toml` の `url` を指します。HTML ページは相対リンクなのでローカルでも動きます。ページの URL に `?lang=en` または `?lang=ja` を付けると表示言語を指定できます。

Python 3.11 以降と `dpkg-deb` が必要です。`ingest` と `sync` には認証済みの `gh` も必要です。

## ライセンス

このリポジトリのコード（`scripts/`、`.github/`、`site/`、`worker/` と設定ファイル）は [MIT License](LICENSE) で公開しています。次のものは対象外です。

- `debs/` のパッケージ。それぞれのプロジェクトのライセンスで配布しています。
- `packages/` にある各パッケージの説明、アイコン、スクリーンショット、プレビュー画像。各パッケージのプロジェクトに属します。
- `site/icons/sileo.png` と `site/icons/zebra.png`。Sileo と Zebra のアプリアイコンで、それぞれのプロジェクトに属します。
