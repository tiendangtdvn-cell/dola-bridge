# Cầu Dola riêng

Cầu phân phối Dola độc lập, không dính TD Studio. Trang web tiếng Việt để tự gen:
nhập prompt, chọn ảnh tham chiếu, thời lượng, tỉ lệ, model; cầu tự chọn bể còn
điểm (bể 1 / bể 2), failover khi bể tắt, poll tới khi clip xong.

Chỉ dùng thư viện chuẩn Python 3.11+, không cần cài thêm gì.

## Chạy trên máy pool2 (bug-free-chainsaw)

Cầu chạy cạnh dola-pool bể 2: bể 2 qua `http://127.0.0.1:8002`,
bể 1 qua URL public của máy automatic-xylophone.

```bash
cd /workspaces/codespaces-blank
git clone https://github.com/tiendangtdvn-cell/dola-bridge.git
cd dola-bridge
cp .env.example .env   # rồi điền khóa hai bể + mật khẩu, KHÔNG commit file này
set -a; . ./.env; set +a
python3 server.py
```

Biến môi trường:

| Biến | Ý nghĩa |
|---|---|
| `DOLA_POOL1_BASE` | URL public bể 1, vd `https://automatic-xylophone-...-8002.app.github.dev` |
| `DOLA_POOL1_KEY` | API key bể 1 |
| `DOLA_POOL2_BASE` | mặc định `http://127.0.0.1:8002` |
| `DOLA_POOL2_KEY` | API key bể 2 (lấy từ `.env.local` của dola-pool trên cùng máy) |
| `BRIDGE_PASSWORD` | mật khẩu vào trang web |
| `PORT` | mặc định `8010` |
| `BRIDGE_PUBLIC_BASE` | (tùy chọn) URL public của cầu, vd `https://bug-free-chainsaw-...-8010.app.github.dev`. Đặt thì ảnh tham chiếu được phục vụ qua `/media/...` để bể 1 ở máy khác tải được; không đặt thì gửi thẳng data URI cho bể. |

## Mở cổng public

Trong VS Code: tab Ports → cổng 8010 → chuột phải → Port Visibility → Public.
Hoặc từ terminal trong codespace:

```bash
gh codespace ports visibility 8010:public
```

Link vào trang: `https://<tên-codespace>-8010.app.github.dev/`
Đăng nhập bằng `BRIDGE_PASSWORD` một lần, cookie nhớ 30 ngày.

Lưu ý: cổng public + mật khẩu là lớp bảo vệ duy nhất, đặt mật khẩu khó đoán.
Máy codespace tự tắt khi để không khoảng 30 phút; mở lại máy là supervisor
dựng cầu lên theo (xem dưới). Việc đang chạy dở khi cầu restart sẽ đánh dấu
"Gián đoạn", danh sách việc cũ giữ trong `jobs.json`.

## Supervisor mẫu (tự lên khi mở máy)

`supervisor.sh` cạnh server.py:

```bash
#!/bin/bash
cd "$(dirname "$0")"
set -a; . ./.env; set +a
while true; do
  python3 server.py >> bridge.log 2>&1
  sleep 5
done
```

Cắm vào `.vscode/tasks.json` của workspace máy pool2 dạng automatic task
giống dola-pool supervisor hiện có, chạy `bash dola-bridge/supervisor.sh`.
Đồng thời giữ cổng 8010 public trong vòng supervisor nếu muốn chắc chắn:

```bash
gh codespace ports visibility 8010:public || true
```

## Logic phân phối

- Kiểm `/health` từng bể: nick dùng được khi còn điểm
  (`used_today < daily_limit`), không rate-limit/quota-block.
- Chọn bể sức chứa (tổng điểm còn lại) cao nhất; hòa thì bể 1 trước.
- Gửi việc đúng một lần mỗi bể; failover sang bể kia khi lỗi kết nối,
  302/404/5xx hoặc bể không trả mã việc. Lỗi 4xx khác (bị từ chối nội dung)
  dừng ngay, không đốt lượt bể kia.
- Bể đã nhận việc thì poll đúng bể đó tối đa 30 phút, không gửi trùng.
- Hàng đợi: tối đa 4 việc chạy song song.

## Test cục bộ

```bash
python3 test_mock.py
```

Dựng 2 pool giả, kiểm login, info, tạo việc, failover 404, lỗi 4xx dừng.
