# 終盤の再起動確認

残りおおよそ40分で行う。`isuctl reboot-check` は既定でこの手順を印刷するだけである。ホストを再起動するのは `--confirm` を付けたときだけ。確認なしでは再起動しない。

1. いまのアプリとデータが残っていることを控える
2. 設定した全ホストを、記載順で再起動する
3. 手で起動しなくてもアプリが戻ることを見る。unit が active で、HTTP probe が通ること。`isuctl check` だけでは失敗にならないので、`reboot-check --confirm` 自身が落とす
4. ベンチを走らせ、成功と、再起動前のデータが読めることを確認する
5. 逆順など、別の順序でもう一度全ホストを再起動する
6. 同じ復帰とベンチを確認する

Web サーバや DB の種類は問わない。戻るべきなのは、その構成のアプリとデータである。compose ではホスト再起動の代わりに service の restart を同じ2順序で行う。

```bash
isuctl reboot-check
isuctl reboot-check --confirm
```
