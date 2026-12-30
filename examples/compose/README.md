# 手元 Docker Compose でループを回す

過去問をローカルの compose で動かし、`discover` から `pack` までを SSH なしで通すための見本です。中身は汎用の web / app / db / bench で、特定の年度の問題ではありません。競技ホストの Ansible inventory は変えません。

ファイル名は `isucon.example.toml` です。手元の `isucon.toml` は gitignore されるので、見本は別名で置いてあります。`project_dir` はこのファイルからの相対パスです。`local_dir`（`./work`）は、コマンドを起動したディレクトリからの相対パスです。

## 起動

```bash
# キットのルートで
isuctl provision --config examples/compose/isucon.example.toml
isuctl discover --config examples/compose/isucon.example.toml
isuctl sync-down --config examples/compose/isucon.example.toml
# work/ を編集してコミットしてから
isuctl deploy --config examples/compose/isucon.example.toml --branch HEAD
isuctl check --config examples/compose/isucon.example.toml
isuctl bootstrap --config examples/compose/isucon.example.toml
isuctl bench --config examples/compose/isucon.example.toml
isuctl pull --config examples/compose/isucon.example.toml
isuctl analyze && isuctl pack
isuctl bench-note
isuctl rollback --config examples/compose/isucon.example.toml --ref HEAD~1
```

`past-problem/` は骨格です。過去問の compose に差し替えるときは、`service` 名とログのパス、`source_dest`（Dockerfile の `COPY` 元）をその問題に合わせます。Go のバイナリはイメージのビルド時に焼かれるので、コンテナの中のソースを直してもプロセスは変わりません。

`sync-down` は自動で取得元を選びます。コンテナの `remote_app_dir` に、`source_dest` と同じ系統の実装ソースや `go.mod` / `package.json` などのビルドファイルがあれば、今まで通りコンテナから取ります。SQL、シェル、静的ファイルだけのときはソースと見なしません。マルチステージで実行イメージがバイナリや補助ファイルだけのときは、`project_dir` の `source_dest` を読みます。取得元は日本語で出します。どちらにもソースが無いときは終了コード 1 で止まり、作業ツリーを ready にせず、バイナリだけのコミットも残しません。`source_dest` は `deploy` と同じく `project_dir` 内の相対パスです。ディレクトリのシンボリックリンクは、`project_dir` の内側でもスキップしてその旨を出します。外を指すリンクはコピーしません。`.env` や `*.pem` は初回コミットに入れません。`source_dest` から取った作業ツリーは、除外ファイル以外 `source_dest` と一致します。コンテナの `sql/` は重ねません。コンテナから取ったときだけ、従来通り `sql/` と `schema.sql` を足します。`deploy` は `sync-down` と同じ除外規則で、それらのファイルと `vendor` / `tmp` / `*.log` を `source_dest` に残します。展開や入れ替えに失敗したときは `source_dest` を元のまま残します。読めないディレクトリやファイルがあるときも、入れ替えの前にパスを出して止まります。一時ディレクトリを消せないときは、残ったパスを出します。掃除の chmod はシンボリックリンクを辿らず、プロジェクトの外は変えません。除外ディレクトリの中の読めないファイルも、同じ日本語エラーで止まります。作業ツリーにソースが無い `deploy` は `source_dest` を触る前に止まります。

`local_dir` にすでにファイルがあるときの再実行は中止します。未コミットの変更もコミット履歴も残します。やり直すときは `local_dir` を退避してください。`deploy` が ref を build context に置いて `docker compose build` と `up -d --wait` します。未コミットの変更はイメージに入りません。

`compose.file` を設定すると、そのファイルだけが使われ、同じディレクトリの `compose.override.yaml` は読み込まれません。override も使いたいときは `file` を空のままにしてください。

`bench_command` は `docker compose run` のコマンド引数です。compose 側でベンチバイナリを `entrypoint` にしているときは、フラグだけを書きます。

Alpine の nginx は LTSV を `/etc/nginx/http.d/` に置きます。`/etc/nginx/conf.d` が無い（または root コンテキストで include される）イメージでも `bootstrap` が選びます。 LTSV には `size:$body_bytes_sent` を含めます。alp はこのフィールドが無い行を無視します。

web / db コンテナを作り直すと、`bootstrap` がコピーしたログ設定は消えます。測る前にもう一度 `bootstrap` します。

## macOS の Docker Desktop

Docker Desktop のポート転送は、macOS の somaxconn（おおよそ 128）を超える同時接続で RST を返します。公開ポート（この見本では `127.0.0.1:18080`）に対してホストから `go run` したベンチは、その上限でスコアが落ちます。ベンチは compose ネットワークの内側で走らせます。`bench` は profile `bench` の service で、通常の `up` では起動しません。`isuctl bench` が次を実行します。

```text
docker compose --profile bench run --rm --no-deps bench ./bench -target http://web
```

過去問のベンチバイナリは `past-problem/bench/` に置き、`bench_command` をその引数に合わせます。`isuctl bench` は出力からスコアと成否を読み、`out/bench-runs.jsonl` に実行時刻とビルド id と一緒に残します。`pack.md` の先頭に最新の記録を出します。スコアが無いときはその旨を書きます。手元のメモは今まで通り `isuctl bench-note` です。

## コマンドと docker compose

| isuctl | docker compose |
| --- | --- |
| discover | 各 service で `exec`（アプリディレクトリ、nginx / Apache / MySQL / PostgreSQL） |
| sync-down | コンテナにソースがあれば `cp service:<remote_app_dir>/.`。バイナリだけなら `project_dir`/`source_dest` を `local_dir` へ。`project_dir` は書き換えない |
| deploy | `git archive` を `source_dest` へ、`build`、`up -d --wait` |
| check | `ps --format json`。web は `nginx -t` または `apachectl -t`。HTTP はネットワーク内 |
| provision | `up -d --build --wait` |
| rollback | 手元を `--ref` に reset してから deploy |
| bootstrap | nginx / Apache の LTSV を `cp` して reload。MySQL は cnf を `cp` して `restart`。PostgreSQL は `psql` で `ALTER SYSTEM SET log_min_duration_statement` と `pg_reload_conf()`。`pg_stat_statements` は `shared_preload_libraries` に入っているときだけ `CREATE EXTENSION` |
| snapshot | コンテナ内で tar し、`cp` で `out/snapshots/` へ |
| pull | ファイルは `cp` で `out/raw/<時刻>/<ホスト名>/`。`slow_log_via = "stderr"` のときは `logs --no-color` |
| bench | `--profile <bench_profile> run --rm --no-deps <bench_service> <bench_command>`。スコアと成否とビルド id を `out/bench-runs.jsonl` へ |
| ensure-access | 何もしない（SSH の鍵配布はしない） |
| analyze / pack / bench-note | 手元のファイルだけ。pack の省略時は最新の全ホスト解析（無ければ raw を再集計）。`--host <name>` で 1 台。無い名前は終了コード 1 |

web が2台あるとき、`pull` は `out/raw/<時刻>/web1/access.log` と `web2/access.log` を別々に残します。db も `mysql-slow.log` または `slow.log` をホストディレクトリに分けます。`isuctl analyze` はその全部を足します。`isuctl pack` の省略時は、最新の全ホスト解析を使います。全ホストの解析が無いときは raw を一度だけ解析し直します。`isuctl analyze --host web1` で1台に絞ります。無いホスト名は終了コード 1 で、解析ディレクトリは作りません。同じ秒の `analyze` は `-01` のような接尾辞で別ディレクトリになります。

Apache の LTSV は `request_time` をマイクロ秒で出します。`bootstrap` が対象ホストの `access_time_unit` を `us` にし、`pull` が秒に直してから alp に渡します。MySQL に寄せるときは db ホストを次のようにします。

```toml
[[hosts]]
name = "db1"
host = "db"
role = ["db"]
transport = "compose"
service = "db"
db_kind = "mysql"
slow_log = "/var/log/mysql/mysql-slow.log"
slow_log_via = "file"
```

Apache のときは web ホストの `access_log` を `/var/log/apache2/access.log`（httpd なら `/var/log/httpd/access_log`）にします。
