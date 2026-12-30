# 終盤の停止判定

最終スコアは最後の走行である。同じビルドでも、走行ごとに点は大きく振れる。1本の点や、その日の最高点を最終だとみなさない。

`isuctl stop-check` は、いまのビルドについて残っているスコア、残り時間、1回の所要時間から、あと何回走らせられるかを出す。その回数だけ走らせ直せるときの期待値を閾値にする。最後の走行が閾値以上なら「止める」、下回れば「もう一度回す」。残り回数が減ると閾値も下がるので、終盤ほど止まりやすい。

大会固有の点数は入力にしない。必要なのは、そのビルドで実際に出た点と、時計だけである。

```bash
# 記録は isuctl bench が out/bench-runs.jsonl に残す（SSH でも compose でも）
isuctl bench --score 12345          # SSH。ベンチは起動しない
isuctl stop-check --remaining 20 --run 4
```

`--remaining` と `--run` は分。`--build` を省略すると git HEAD で記録を絞る。記録が無いときは `--scores` と `--last-score` でも計算できる。

compose の `isuctl bench` は今まで通りベンチを起動し、同じ jsonl にビルド id 付きで残す。
