# Social Network API · Tuần 10

Social Network API là REST API Flask cho đăng nhập, làm mới JWT và CRUD bài viết public/private. SQLAlchemy lưu người dùng, bài viết và refresh token trong SQLite. API kiểm tra scope và quyền sở hữu trên từng bài viết. Xem [hợp đồng OpenAPI](openapi.yaml) để biết cấu trúc request và response.

## Kiến trúc

```mermaid
flowchart LR
    Client["Client / curl.exe"] -->|"HTTP JSON + JWT"| API["Gunicorn / Flask"]
    API -->|"SQLAlchemy"| SQLite["SQLite · named volume"]
    API -->|"Rate-limit counters"| Redis["Redis"]
    Prometheus -->|"Scrape api:9100/metrics mỗi 10 giây"| API
    Grafana -->|"PromQL"| Prometheus
```

## Kết quả theo bài

| Bài | Nội dung | Kết quả |
| --- | --- | --- |
| 1 · CI/CD | GitHub Actions chạy pytest và build image. Push lên main publish lên GHCR theo Git SHA. | Workflow và GHCR đã thành công ở Bài 1. Bản hiện tại đã được lint workflow, cài dependency, chạy test và build cục bộ. |
| 2 · Security | Secret qua environment, JWT và ownership, Flask-Talisman, validation và rate limiting qua Redis. | Demo curl.exe kiểm tra HTTP 200, 201, 204, 400, 401, 403, 429 và các header bảo mật. |
| 3 · Monitoring | Exporter Flask, Prometheus, bốn panel RED, rule ApiP95High. | Target UP, bốn panel có dữ liệu thật. Rule live inactive và promtool kiểm tra được chuyển sang firing bằng dữ liệu mô phỏng. [PNG nộp LMS](evidence/monitoring/dashboard.png) |

Nghiệm thu local chạy **30/30 pytest** trên Python 3.12 trong Docker. Cả hai script demo chạy liên tiếp trên cùng Compose project bằng Windows PowerShell 5.1. Demo Monitoring gửi thêm 60 request và quan sát request counter cùng histogram count tăng từ 6 lên 66. Phạm vi chưa kiểm chứng gồm deploy và rollback trên VM, HTTPS/TLS thực tế và GitHub Actions/GHCR của phiên bản mới nhất vì phiên bản này chưa được push. HSTS chỉ được kiểm tra qua HTTPS mô phỏng trong pytest.

## Cài đặt và chạy

Chạy từ `Week10` trong Windows PowerShell với `curl.exe` và Docker Desktop ở chế độ Linux containers. Dùng một Compose project mới cho lượt demo để bắt đầu với bộ đếm Redis trống. Lệnh bên dưới dùng tên `week10-demo`. Nếu tên đã dùng, chọn tên mới và dùng nhất quán trong các lệnh Compose.

```powershell
$env:JWT_SECRET = [guid]::NewGuid().ToString('N') + [guid]::NewGuid().ToString('N')
docker compose -p week10-demo config --quiet
docker compose -p week10-demo build
docker compose -p week10-demo run --rm api python seed.py
docker compose -p week10-demo up -d --wait
docker compose -p week10-demo exec redis redis-cli ping
curl.exe -fsS http://127.0.0.1:8000/healthz
curl.exe -fsS http://127.0.0.1:9090/-/ready
curl.exe -fsS http://127.0.0.1:3000/api/health
```

Compose cũng có thể đọc `JWT_SECRET` từ `.env` nếu biến môi trường chưa được đặt. Giữ khóa giữa các lần khởi động nếu muốn token đã cấp tiếp tục hoạt động. `docker compose -p week10-demo down` dừng demo và giữ volume SQLite cùng dữ liệu Prometheus.

### Chạy Flask trực tiếp

Cần Python 3.11 trở lên và Redis tại `127.0.0.1:6379`, hoặc cấu hình `REDIS_URL` trỏ đến Redis có sẵn. Các lệnh sau dùng SQLite local.

```powershell
python -m venv .venv
$python = ".\.venv\Scripts\python.exe"
& $python -m pip install -r requirements.txt
if (-not (Test-Path .env)) {
    $jwtSecret = & $python -c "import secrets; print(secrets.token_hex(32))"
    (Get-Content .env.example) -replace '^JWT_SECRET=$', "JWT_SECRET=$jwtSecret" | Set-Content .env -Encoding ascii
}
& $python seed.py
& $python -m flask --app app run
```

Giữ `.env` ở máy local. Đổi khóa sẽ làm mất hiệu lực token đã cấp. SQLite dùng file `baseline.db` trong thư mục chạy lệnh. `seed.py` tạo bảng và bổ sung dữ liệu mẫu còn thiếu. Có thể chạy lại mà không ghi đè dữ liệu hiện có.

## Demo qua HTTP

Mở một cửa sổ PowerShell khác. Hai tài khoản mẫu là `alice@example.com` và `bob@example.com`, cùng dùng mật khẩu demo `DemoPassword123`.

```powershell
$api = "http://127.0.0.1:5000"  # Dùng cổng 8000 với Compose
Invoke-RestMethod "$api/healthz"

$tokens = Invoke-RestMethod "$api/auth/login" -Method Post -ContentType "application/json" -Body (@{
    email = "alice@example.com"
    password = "DemoPassword123"
} | ConvertTo-Json)
$tokens = Invoke-RestMethod "$api/auth/refresh" -Method Post -ContentType "application/json" -Body (@{
    refresh_token = $tokens.refresh_token
} | ConvertTo-Json)
$headers = @{ Authorization = "Bearer $($tokens.access_token)" }

Invoke-RestMethod "$api/posts" -Headers $headers
$post = Invoke-RestMethod "$api/posts" -Method Post -Headers $headers -ContentType "application/json" -Body (@{
    content = "Bai viet demo"
    visibility = "private"
} | ConvertTo-Json)
$postUrl = "$api/posts/$($post.id)"
Invoke-RestMethod $postUrl -Headers $headers
Invoke-RestMethod $postUrl -Method Patch -Headers $headers -ContentType "application/json" -Body (@{
    content = "Da cap nhat"
} | ConvertTo-Json)
Invoke-RestMethod $postUrl -Method Delete -Headers $headers
```

- `posts:read` cho phép liệt kê và đọc bài viết public cùng bài viết private của chính người gọi. Với token của Alice, `GET /posts/post_bob_private` trả HTTP 403.
- `posts:write` cho phép tạo bài viết. Chỉ chủ sở hữu được cập nhật hoặc xóa bài viết của mình, kể cả bài public.
- `PATCH` cập nhật các trường được gửi. `PUT` yêu cầu `content` và dùng `public` nếu bỏ qua `visibility`.
- Access token hết hạn sau 15 phút. Refresh token hết hạn sau 7 ngày. Mỗi lần refresh thành công, client cần lưu refresh token mới.

Để thu hồi tất cả refresh token hiện tại của Alice, chạy lệnh sau từ `Week10`. Các access token đã cấp vẫn có hiệu lực đến khi hết hạn.

```powershell
.\.venv\Scripts\python.exe seed.py --revoke-refresh-tokens alice@example.com
```

## Kiểm thử

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

Pytest dùng SQLite tạm, Flask test client và bộ đếm trong bộ nhớ riêng cho từng ứng dụng test. Có thể chạy trên Python 3.12 trong Docker bằng cùng dependency và lệnh pytest của CI.

```powershell
docker run --rm --mount "type=bind,source=$((Get-Location).Path),target=/src,readonly" -w /src python:3.12-slim sh -ec 'python -m pip install -r requirements.txt && python -m pytest -q -p no:cacheprovider && bash -n deploy.sh'
```

## Giai đoạn 2 · Các lớp bảo vệ

- `JWT_SECRET` được truyền qua môi trường, yêu cầu tối thiểu 32 byte. Chế độ `APP_ENV=production` tắt Flask debug, yêu cầu `REDIS_URL` và chặn lệnh seed tài khoản demo. Đặt cả URL Redis qua môi trường nếu URL chứa mật khẩu.
- Flask-Talisman đặt CSP `default-src 'none'`, `base-uri 'none'`, `frame-ancestors 'none'`, `X-Content-Type-Options: nosniff` và `X-Frame-Options: DENY`. Các phản hồi auth và posts có `Cache-Control: no-store`.
- Production chuyển hướng sang HTTPS, trừ `/healthz` phục vụ health check nội bộ. HSTS có `max-age=31536000` trên HTTPS. Local chạy HTTP. Chỉ kiểm chứng được HSTS trên đường truyền thật khi truy cập qua HTTPS với chứng chỉ hợp lệ.
- Mặc định IP lấy từ kết nối trực tiếp. Chỉ đặt `TRUST_PROXY=1` khi đúng một reverse proxy tin cậy là đường duy nhất vào API. Cấu hình proxy ghi đè `X-Forwarded-For` bằng IP kết nối và `X-Forwarded-Proto` bằng scheme thực tế. Giữ cổng backend ở mạng riêng của proxy hoặc loopback và giới hạn host hợp lệ tại proxy.
- Login giới hạn 5 lần/phút và 20 lần/giờ theo IP. Refresh giới hạn 10 lần/phút và 60 lần/giờ theo IP. Mặc định 120 lần/phút theo IP cho mỗi endpoint. `POST /posts` áp dụng thêm 10 lần/phút theo ID người dùng sau khi xác minh JWT và tra cứu tài khoản. Request lỗi vẫn tính vào hạn mức áp dụng. Khi đạt ngưỡng, API trả JSON `RATE_LIMIT_EXCEEDED`, cùng các header `X-RateLimit-*` và `Retry-After`. Khi nhiều ngưỡng cùng áp dụng, bộ header thể hiện một ngưỡng.
- API kiểm tra kiểu, trường bắt buộc, trường được phép và giới hạn độ dài. Body tối đa 64 KiB. Nội dung bài viết tối đa 5.000 ký tự. API lấy `author_id` từ người dùng đã xác thực, kiểm tra scope lẫn quyền trên bài viết và truy vấn qua SQLAlchemy.

### Demo Docker Compose và curl.exe

Sau khi khởi động Compose, chạy demo Security trước khi gọi các endpoint đăng nhập từ demo khác.

```powershell
New-Item -ItemType Directory -Path evidence/security -Force | Out-Null
powershell -NoProfile -ExecutionPolicy Bypass -File .\demo-security.ps1 |
    Tee-Object -FilePath evidence/security/curl.txt
```

Script dùng `curl.exe` để kiểm tra HTTP 200, 201, 204, 400, 401, 403 và 429. Script kiểm tra header bảo mật, header rate limit và việc Bob bị chặn đọc bài private hoặc sửa/xóa bài của Alice. Output chỉ ghi status, mã lỗi và các header đã chọn. Chạy demo trên dữ liệu mẫu và một cửa sổ rate limit mới. Nếu chạy lại ngay, đợi hạn mức phút hết hoặc tạo Compose project demo riêng. Hạn mức login theo giờ vẫn áp dụng.

API được bind vào loopback và Redis chỉ có cổng nội bộ Docker. Nếu đổi cổng bằng `WEEK10_PORT`, truyền URL tương ứng qua `-Api`. Log kiểm thử lưu local trong `evidence/security/`.

## Giai đoạn 3 · Monitoring

Compose chạy Flask, Redis, Prometheus và Grafana. `prometheus_flask_exporter` đếm request theo HTTP method và status, đồng thời ghi histogram độ trễ theo mẫu route như `/posts/<id>`. Metrics không dùng nội dung request, token, user ID hoặc post ID làm label. Health check và scrape không tính vào RED.

Trong Compose demo, Gunicorn dùng một worker với bốn thread để listener metrics đọc chung registry của worker. Prometheus scrape `http://api:9100/metrics` mỗi 10 giây qua mạng Docker. Cổng 9100 chỉ ở trong Docker và `/metrics` trên cổng API trả 404. Listener riêng chỉ phục vụ metrics, nên scrape không đi qua JWT, Flask-Limiter hay luồng HTTPS redirect của API. Image triển khai thông thường dùng entry point hai worker. Khi bật monitoring cho triển khai nhiều worker, cần cấu hình thu thập multiprocess hoặc scrape từng instance chạy một worker.

Nếu vừa chạy demo Security trên cùng Compose project, đợi 61 giây trước demo Monitoring để cửa sổ rate limit login theo phút hết hạn. Nếu chỉ chạy Monitoring, bỏ qua lệnh đợi và kiểm tra target `social-api` đã UP.

```powershell
Start-Sleep -Seconds 61
New-Item -ItemType Directory -Path evidence/monitoring -Force | Out-Null
powershell -NoProfile -ExecutionPolicy Bypass -File .\demo-monitoring.ps1 |
    Tee-Object -FilePath evidence/monitoring/demo.txt
```

Prometheus Targets có tại [localhost:9090/targets](http://127.0.0.1:9090/targets). Grafana tự provision datasource và [dashboard RED](http://127.0.0.1:3000/d/week10-red/social-network-api-red). Grafana demo cấp quyền Viewer qua loopback. Script chạy sau khi target `social-api` chuyển `UP`, dùng tài khoản mẫu tạo traffic GET thật và kiểm tra các truy vấn qua datasource Grafana. Mở URL khoảng thời gian cố định ở cuối output để xem lại traffic, rồi chụp PNG của toàn dashboard. Có thể đổi cổng qua `WEEK10_PORT`, `PROMETHEUS_PORT` và `GRAFANA_PORT`, đồng thời truyền các URL tương ứng vào script.

Dashboard dùng cửa sổ một phút. Request Rate tính từ `rate(flask_http_request_total[1m])`. Error Rate chia rate HTTP 5xx cho rate của toàn bộ request và hiển thị theo phần trăm. Hai panel Duration tính `histogram_quantile` trên rate của các bucket `flask_http_request_duration_seconds_bucket` đã gộp theo `le`, rồi đổi giây sang mili giây. Khi target còn UP và không có request, hai panel rate hiển thị 0. Hai panel latency để trống khi không có quan sát.

### Alert ApiP95High

Prometheus nạp một rule `ApiP95High`. Rule chuyển sang firing khi p95 trong cửa sổ một phút vượt 1 giây liên tục trong 5 phút. Đây là ngưỡng minh họa của bài tập. SLO production cần được xác lập riêng. Xem trạng thái live tại [Prometheus Alerts](http://127.0.0.1:9090/alerts).

```powershell
docker compose -p week10-demo exec prometheus promtool check config /etc/prometheus/prometheus.yml
docker run --rm --mount "type=bind,source=$((Get-Location).Path)/monitoring,target=/monitoring,readonly" -w /monitoring --entrypoint /bin/promtool prom/prometheus:v3.5.0 test rules alert.test.yml
```

Test `promtool` dùng histogram mô phỏng để xác nhận `pending` trước khi đủ 5 phút và `firing` sau đó, trên cùng rule được nạp live. Dữ liệu mô phỏng chỉ tồn tại trong test. Dashboard lấy dữ liệu từ request thực.

## GitHub Actions và GHCR

Từ Git root, stage các file của phiên bản hiện tại rồi kiểm tra danh sách trước khi commit. Workflow đã nằm trong Git. Lệnh push do người dùng thực hiện.

```powershell
cd D:\HK1_2627_INT3505E_2
git add -- Week10/.gitattributes Week10/.gitignore Week10/README.md Week10/app.py Week10/docker-compose.yml Week10/openapi.yaml Week10/requirements.txt Week10/test_app.py Week10/demo-monitoring.ps1 Week10/monitoring
git diff --cached --stat
git commit -m "Add Week10 monitoring and acceptance updates"
git push origin main
gh run list --workflow ci.yml --limit 5
gh run watch <RUN_ID> --exit-status
```

Thay `<RUN_ID>` bằng ID từ danh sách. Có thể xem tab **Actions** trên GitHub nếu chưa có GitHub CLI. Workflow lọc thay đổi theo `Week10/**` và file workflow. Job image chạy sau khi pytest pass. Chỉ push lên `main` mới publish bằng `GITHUB_TOKEN` với quyền `packages: write`. Kiểm tra tag SHA đầy đủ trong log job **Publish image** hoặc trong trang package. Đường dẫn image của repository hiện tại là `ghcr.io/hoanglax/hk1_2627_int3505e_2/social-network-api:<GIT_SHA>`.

## Triển khai trên Ubuntu

VM cần Docker Engine, Bash, curl, flock, reverse proxy kết thúc TLS và một Redis riêng mà container API truy cập được. Tài khoản deploy cần quyền chạy Docker. Với package private, đăng nhập GHCR trên VM bằng thông tin có quyền đọc package. Tạo `~/.config/week10/api.env` với quyền `600`. Đặt `JWT_SECRET` dài ít nhất 32 byte, `REDIS_URL` và `TRUST_PROXY=1` nếu proxy đáp ứng các điều kiện trên. Giữ nguyên khóa giữa các lần cập nhật để token đã cấp tiếp tục hoạt động.

Sau khi image SHA được publish, chạy từ bản checkout trên VM.

```bash
bash Week10/deploy.sh "$GIT_SHA" ghcr.io/hoanglax/hk1_2627_int3505e_2/social-network-api
curl -fsS http://127.0.0.1:8000/healthz
```

Script pull đúng tag SHA, tạo schema khi cần và gắn lại volume `week10-social-data`. Dùng cơ sở dữ liệu production với tài khoản được cấp riêng. Trong lúc cập nhật, container cũ tạm dừng và được giữ lại để khôi phục nếu ứng viên không trả HTTP 200. Cách này có gián đoạn ngắn khi thay container. Port được bind vào loopback của VM. Có thể đặt `WEEK10_PORT` hoặc `WEEK10_ENV_FILE` khi triển khai thủ công. Sau khi cấu hình TLS, dùng `curl -i https://<hostname>/healthz` để kiểm tra `Strict-Transport-Security: max-age=31536000`.

Để chuẩn bị triển khai tự động, tạo GitHub environment `week10-production` với secrets `WEEK10_SSH_HOST`, `WEEK10_SSH_USER`, `WEEK10_SSH_KEY` và `WEEK10_SSH_KNOWN_HOSTS`. Xác minh SSH host key trước khi lưu known_hosts. Sau khi chuẩn bị VM, quyền pull package và env file trên VM, đặt repository variable `ENABLE_WEEK10_DEPLOY=true`. Job deploy gửi script qua SSH sau khi job publish thành công.

Giữ `PROGRESS.md`, `evidence/`, file môi trường, database, cache, môi trường ảo và log ở local. Nộp riêng `evidence/monitoring/dashboard.png` lên LMS.
