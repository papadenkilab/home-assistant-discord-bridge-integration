# Discord Bridge カスタム統合 for Home Assistant

Home Assistant の認証付き API 経由で Discord を使うためのカスタム統合です。新しいポートは開けません。外部のプログラムは、DuckDNS 等で既に公開されている Home Assistant の HTTPS アドレスに、Home Assistant の長期アクセストークンでアクセスします。

2つのモードが使えます（片方だけでも、両方でも可）。

- **直接モード**：この統合自体が Discord の REST API と通信します。Bot トークンはこの Home Assistant の中にだけ保存されます。Gateway には接続しない（REST のみ）ので、アドオンと同じトークンを使っても二重ログインになりません。
- **ブリッジモード**：宅内の Discord Bridge アドオンのキューを中継します。

できること（直接モード）：チャンネル履歴の取得（添付・埋め込み・スタンプ含む）、監視チャンネルの新着取得と既読管理、投稿とファイル添付（25MB まで）、メッセージの検索・編集・削除、リアクションの追加・削除・一覧、ピン留めの一覧・追加・解除、フォーラム投稿の作成・一覧・タグ付け替え・アーカイブ／復帰・ピン留め／解除、チャンネルの作成・変更、投票の作成・結果取得・早期終了、サーバーの予定イベントの一覧・作成。

所有者（管理者）は Home Assistant の認証が必須で、既定では管理者ユーザーのみ許可されます。家族など複数人で同じ Bot を共用する場合は、メンバーごとに専用トークンを発行でき、メンバーは Home Assistant 本体には触れず、許可された範囲の Discord 操作だけができます（後述）。API の詳細仕様（エンドポイント一覧、リクエスト形式、権限の対応、運用方法）は、作者の解説記事にまとめています。

## 関連プロジェクト：Discord Bridge アドオン

姉妹プロジェクトとして、Home Assistant アドオン版の **Discord Bridge** があります。アドオン版は Discord の Gateway に常駐し、許可したユーザーの発言をキューに保存します。この統合のブリッジモードは、そのキューを Home Assistant の認証付き API 越しに中継するためのものです。

- リポジトリ：https://github.com/papadenkilab/home-assistant-discord-bridge

## インストール

### Marketplace / HACS で入れる

Home Assistant 2026.11 以降は標準搭載の Marketplace、それ以前は HACS から入れられます。どちらのボタンも、自分の Home Assistant でこのリポジトリを開きます（カタログ未掲載のため、案内に従ってカスタムリポジトリとして追加してください）。

Marketplace（2026.11 以降）：

[![Home Assistant を開いて、Marketplace でこのリポジトリを表示する](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=papadenkilab&repository=home-assistant-discord-bridge-integration&category=integration)

HACS（2026.11 より前）：

[![Home Assistant を開いて、このリポジトリを HACS に登録するダイアログを表示する](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?repository=https%3A%2F%2Fgithub.com%2Fpapadenkilab%2Fhome-assistant-discord-bridge-integration&category=integration)

手動で追加する場合は、Marketplace の「Add from link」（HACS では「⋮」→「カスタムリポジトリ」）で、リポジトリに `https://github.com/papadenkilab/home-assistant-discord-bridge-integration`、カテゴリに「統合」を指定します。追加後、「Discord Bridge」をダウンロード（インストール）し、案内があれば Home Assistant を再起動します。

### 手動で入れる

`custom_components/discord_bridge/` を HA の `/config/custom_components/` にコピーし、Home Assistant を再起動します。

その後、「設定」→「デバイスとサービス」→「統合を追加」→「Discord Bridge」で入力します。

## 設定項目

- **Discord の Bot トークン（直接モード）**：アドオンの設定で使っている `discord_token` と同じ値です。
- **Discord サーバー（ギルド）の ID**：Discord の開発者モードでサーバーアイコンを右クリック→「IDをコピー」。
- **監視するチャンネルID（カンマ区切り）**：新着取得の対象です。
- **対象の Discord ユーザーID**：新着取得のフィルタに使います。その人の発言だけが返ります。
- **Bridge のアドレス／キュートークン（ブリッジモード）**：直接モードだけなら空欄で構いません（どちらか一方のトークンは必須）。
- **管理者ユーザーを必須にする**：既定 ON 推奨。

設定の検証では、入力されたトークンで実際に接続確認をします（メッセージ内容は保存されません）。

## 複数ユーザー（メンバー）

家族それぞれのアシスタントが、同じ統合・同じ Bot を共用できます。メンバーは統合のオプション画面で追加・編集・削除・トークン再発行ができ、専用ヘッダ `X-Discord-Bridge-Token` で認証します。トークンは発行時に1回だけ表示され、保存は SHA-256 ハッシュのみです。編集ではロール・チャンネル許可リスト・署名の ON/OFF と署名表記・Discord ユーザーID をトークンを変えずに変更できます。署名表記はメンバー名と別に設定でき（空ならメンバー名）、署名は「— {署名表記}」になります。

- **ロール**：`poster`（許可チャンネルへの投稿・フォーラム投稿・投票・リアクション＋閲覧＋自分の発言の受信）／`reader`（閲覧＋自分の受信のみ）。編集・削除・チャンネル管理・イベント・ピンは所有者のみです。
- **チャンネル許可リスト**：投稿先・閲覧範囲をメンバーごとに制限できます（スレッドは親フォーラムで判定）。
- **署名フッター**：有効なメンバーの投稿の末尾に「— {署名表記}」が自動で付きます（メンバーごとに切替可。署名表記が空ならメンバー名。本文が空の添付・フォーラム・投票投稿では署名自体が本文になります。投票と編集にも署名が付き、編集で署名は消せません）。
- **受信の分離**：新着取得と既読管理はメンバー単位に分かれ、自分の発言だけが見えます。既読カーソルも人ごとに分離されます。
- **HA ユーザー対応付け**：メンバー編集で Home Assistant ユーザーID を設定すると、その HA ユーザーはメンバーとして扱われます（管理者なら所有者権限を保持）。HA認証で投稿してもメンバー署名が付きます。
- **オーナー署名**：対応付けのない HA ユーザーの投稿にも、メンバーが設定されている場合は署名が付きます（オプション「オーナー署名／アドオン内部トークン」で表記を設定、空なら HA ユーザー名）。メンバー未登録の間は同オプションで有効化しない限り従来の挙動と同一です。
- **アドオン直接経路**：アドオン側にもメンバー別トークンと署名があり、`require_member_token_for_send` を有効化するとキュートークン単独の送信は拒否されます。その場合は統合オプションの内部トークンとアドオンの `internal_token` に同じ値を設定してください。書き込み操作は実行者・操作・対象IDが Home Assistant のログに記録されます。

## 添付ファイルの上限

添付は Home Assistant を経由するため、上限は3か所にあります。

1. **リバースプロキシ**：NGINX Home Assistant SSL proxy アドオンの `client_max_body_size_megabytes`（既定 **1**）。これが実質の上限になっている場合は、アドオン設定で `30` などに上げて再起動してください。
2. **Home Assistant 本体**：リクエストボディ上限 16MiB。統合側で添付ビューだけ 27MiB へ引き上げ済みです（v1.3.1〜）。
3. **Discord**：Bot のアップロード上限 25MiB。統合でもこれを超えるファイルは拒否します。

## Bot の権限について（直接モード）

履歴を読むには対象チャンネルの「チャンネルを見る」「メッセージ履歴を読む」、投稿するには「メッセージを送信」が必要です。チャンネルの作成・変更、投票、イベントには、それぞれサーバー／チャンネル側の対応する管理権限が必要です。スレッドのアーカイブ／復帰とフォーラム投稿のピン留め／解除には「スレッドの管理」、メッセージのピン留め・解除には対象チャンネルの「メッセージをピン留め」、他人のメッセージの削除には「メッセージの管理」が必要です。メッセージ検索で内容による絞り込みを使う場合は、Bot の Message Content Intent を有効にしてください。権限が足りない操作は Discord が 403 を返し、この統合はそれをそのまま返します。

## ライセンス

MIT
