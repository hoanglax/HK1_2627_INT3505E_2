# Social Network API · Tuần 10

Baseline API chạy trên Flask và SQLite. Xem [hợp đồng OpenAPI](openapi.yaml) để biết cấu trúc request và response.

## Cài đặt và chạy

Chạy các lệnh PowerShell từ thư mục `Week10`. Cần Python 3.11 trở lên.

```powershell
python -m venv .venv
$python = ".\.venv\Scripts\python.exe"
& $python -m pip install -r requirements.txt
$jwtSecret = & $python -c "import secrets; print(secrets.token_hex(32))"
(Get-Content .env.example) -replace '^JWT_SECRET=$', "JWT_SECRET=$jwtSecret" | Set-Content .env -Encoding ascii
& $python seed.py
& $python -m flask --app app run
```

Tạo `.env` một lần. Lệnh tạo khóa sẽ ghi đè `.env` nếu chạy lại và các token đã cấp sẽ mất hiệu lực khi đổi khóa. SQLite dùng file `baseline.db` trong thư mục chạy lệnh. `seed.py` tạo bảng và bổ sung dữ liệu mẫu còn thiếu. Có thể chạy lại mà không ghi đè dữ liệu hiện có.

## Demo qua HTTP

Mở một cửa sổ PowerShell khác. Hai tài khoản mẫu là `alice@example.com` và `bob@example.com`, cùng dùng mật khẩu demo `DemoPassword123`.

```powershell
$api = "http://127.0.0.1:5000"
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

Pytest dùng cơ sở dữ liệu SQLite tạm và Flask test client.


## Giai đoạn 1 · Docker

Từ `Week10`, tạo `.env` theo phần cài đặt nếu file chưa có. Các lệnh sau chạy trên PowerShell với Docker ở chế độ Linux containers.

```powershell
docker build -t week10-stage1:local .
docker volume create week10-demo-data
docker run --rm --env-file .env -e DATABASE_URL=sqlite:////data/baseline.db --mount type=volume,source=week10-demo-data,target=/data week10-stage1:local python seed.py
docker run -d --name week10-demo --env-file .env -e DATABASE_URL=sqlite:////data/baseline.db --mount type=volume,source=week10-demo-data,target=/data -p 127.0.0.1:8000:8000 week10-stage1:local
(Invoke-WebRequest http://127.0.0.1:8000/healthz -UseBasicParsing).StatusCode
docker exec week10-demo id
```

Sau khi Gunicorn khởi động, health check trả `200`. Có thể chạy lại phần demo HTTP với `$api = "http://127.0.0.1:8000"`. Khi thay container demo, chạy `docker rm -f week10-demo` và lặp lại lệnh `docker run -d` với cùng volume. Giữ volume để giữ cơ sở dữ liệu. `--env-file` truyền secrets lúc chạy, còn tùy chọn `-e DATABASE_URL` ghi đè URL dùng cho Flask cục bộ.

## GitHub Actions và GHCR

Từ Git root, thêm và commit các file của tuần 10 cùng workflow. Lệnh push do người dùng thực hiện.

```powershell
cd D:\HK1_2627_INT3505E_2
git add -- Week10 .github/workflows/ci.yml
git diff --cached --stat
git commit -m "Add Week10 Docker and CI/CD"
git push origin main
gh run list --workflow ci.yml --limit 5
gh run watch <RUN_ID> --exit-status
```

Thay `<RUN_ID>` bằng ID từ danh sách. Có thể xem tab **Actions** trên GitHub nếu chưa có GitHub CLI. Workflow lọc thay đổi theo `Week10/**` và file workflow. Job image chạy sau khi pytest pass. Chỉ push lên `main` mới publish bằng `GITHUB_TOKEN` với quyền `packages: write`. Kiểm tra tag SHA đầy đủ trong log job **Publish image** hoặc trong trang package. Đường dẫn image của repository hiện tại là `ghcr.io/hoanglax/hk1_2627_int3505e_2/social-network-api:<GIT_SHA>`.

## Triển khai trên Ubuntu

VM cần Docker Engine, Bash, curl và flock. Tài khoản deploy cần quyền chạy Docker. Với package private, đăng nhập GHCR trên VM bằng thông tin có quyền đọc package. Tạo `~/.config/week10/api.env` với quyền `600` và đặt `JWT_SECRET` dài ít nhất 32 byte. Giữ nguyên khóa giữa các lần cập nhật để token đã cấp tiếp tục hoạt động.

Sau khi image SHA được publish, chạy từ bản checkout trên VM.

```bash
bash Week10/deploy.sh "$GIT_SHA" ghcr.io/hoanglax/hk1_2627_int3505e_2/social-network-api
curl -fsS http://127.0.0.1:8000/healthz
```

Script pull đúng tag SHA, seed khi file SQLite chưa tồn tại và gắn lại volume `week10-social-data`. Trong lúc cập nhật, container cũ tạm dừng và được giữ lại để khôi phục nếu ứng viên không trả HTTP 200. Cách này có gián đoạn ngắn khi thay container. Port được bind vào loopback của VM. Có thể đặt `WEEK10_PORT` hoặc `WEEK10_ENV_FILE` khi triển khai thủ công.

Để chuẩn bị triển khai tự động, tạo GitHub environment `week10-production` với secrets `WEEK10_SSH_HOST`, `WEEK10_SSH_USER`, `WEEK10_SSH_KEY` và `WEEK10_SSH_KNOWN_HOSTS`. Xác minh SSH host key trước khi lưu known_hosts. Sau khi chuẩn bị VM, quyền pull package và env file trên VM, đặt repository variable `ENABLE_WEEK10_DEPLOY=true`. Job deploy gửi script qua SSH sau khi job publish thành công.

Minh chứng kiểm thử cục bộ nằm trong [evidence/cicd](evidence/cicd).
