# Week 11–12 · SOA — API Design Patterns

Bài tập phân tích GitHub REST API công khai tại `https://api.github.com`, tập trung vào các tài nguyên repository, issue, pull request và webhook. Các đường dẫn dưới đây tương đối so với địa chỉ gốc này.

## Các pattern

| Pattern | Endpoint minh họa | Cách GitHub áp dụng |
| --- | --- | --- |
| Standard Methods | `GET /repos/{owner}/{repo}/issues`, `GET /repos/{owner}/{repo}/issues/{issue_number}`, `POST /repos/{owner}/{repo}/issues` | `GET` đọc bộ sưu tập hoặc một tài nguyên. `POST` trên bộ sưu tập tạo issue mới, thành công trả `201 Created`. [Danh sách issue](https://docs.github.com/en/rest/issues/issues#list-repository-issues), [Đọc issue](https://docs.github.com/en/rest/issues/issues#get-an-issue), [Tạo issue](https://docs.github.com/en/rest/issues/issues#create-an-issue) |
| Partial Update | `PATCH /repos/{owner}/{repo}/issues/{issue_number}` | Payload `{"title":"Tiêu đề mới"}` cập nhật tiêu đề mà không cần gửi lại toàn bộ issue. [Cập nhật issue](https://docs.github.com/en/rest/issues/issues#update-an-issue) |
| Custom Methods | `PUT /repos/{owner}/{repo}/pulls/{pull_number}/merge` | `merge` biểu diễn thao tác nghiệp vụ hợp nhất pull request. GitHub kiểm tra khả năng hợp nhất và trả kết quả có trường `merged`. [Hợp nhất pull request](https://docs.github.com/en/rest/pulls/pulls#merge-a-pull-request) |
| Pagination | `GET /repos/{owner}/{repo}/issues?per_page=2&page=1` | `per_page` đặt kích thước trang, `page` chọn trang. Khi có trang kế tiếp, phản hồi cung cấp URL trong header `Link` với `rel="next"`. [Phân trang REST](https://docs.github.com/en/rest/using-the-rest-api/using-pagination-in-the-rest-api) |
| Filtering | `GET /repos/{owner}/{repo}/issues?state=open&labels=bug` | Máy chủ lọc issue đang mở và có nhãn `bug` trước khi trả kết quả. [Tham số liệt kê issue](https://docs.github.com/en/rest/issues/issues#list-repository-issues) |
| Nested Resources | `GET /repos/{owner}/{repo}/issues/{issue_number}/comments` | URL thể hiện quan hệ repository → issue → comments. Số issue được xác định trong phạm vi repository. [Bình luận của issue](https://docs.github.com/en/rest/issues/comments#list-issue-comments) |
| Cross References | `GET /repos/{owner}/{repo}/pulls/{pull_number}` | Phản hồi cung cấp `issue_url` và `comments_url`, trỏ đến issue tương ứng và các bình luận. Client có thể dùng các URL này để truy cập tài nguyên liên quan. [Liên kết của pull request](https://docs.github.com/en/rest/pulls/pulls#link-relations) |
| Webhook | `POST /repos/{owner}/{repo}/hooks` | Client đăng ký URL nhận thông báo và sự kiện như `issues`. Khi sự kiện xảy ra, GitHub gửi HTTP `POST` đến URL đã đăng ký, giúp ứng dụng nhận thông báo mà không cần thăm dò định kỳ. [Tạo webhook](https://docs.github.com/en/rest/repos/webhooks#create-a-repository-webhook) |
| Request Retrial và Retry-After | `GET /repos/{owner}/{repo}/issues` | Khi bị giới hạn, GitHub có thể trả `403` hoặc `429`. Nếu có `Retry-After`, chờ số giây được chỉ định. Nếu thiếu header này và `x-ratelimit-remaining` bằng `0`, chờ đến thời điểm Unix trong `x-ratelimit-reset`. Với giới hạn thứ cấp thiếu cả hai tín hiệu đó, chờ ít nhất một phút rồi tăng thời gian chờ theo cấp số nhân nếu lỗi tiếp diễn, với số lần thử hữu hạn. [Xử lý khi vượt giới hạn](https://docs.github.com/en/rest/using-the-rest-api/rate-limits-for-the-rest-api#exceeding-the-rate-limit) |

## Anti-pattern · Duyệt theo số trang trên danh sách biến động

Endpoint thực tế `GET /repos/{owner}/{repo}/issues?sort=created&direction=desc&per_page=2&page=1` trả issue mới nhất trước. Giả sử danh sách ban đầu là `[A, B, C, D]` và trang 1 trả `[A, B]`. Nếu client tự tăng `page` và `X` được thêm lên đầu, trang 2 theo vị trí có thể trả `[B, C]`, lặp `B`. Nếu `A` biến mất, danh sách còn `[B, C, D]` và trang 2 theo vị trí trả `[D]`, bỏ sót `C`. Đây là anti-pattern khi client cần quét mỗi mục đúng một lần trên dữ liệu thường xuyên thay đổi.

Khi nghiệm thu, `Link` của danh sách issue thực tế chứa cả `page` và `after`, còn `Link` của danh sách bình luận cho issue số 1 chỉ chứa `page`. Tình huống trên minh họa hạn chế của phân trang theo vị trí. Client nên dùng nguyên URL `rel="next"` để giữ đầy đủ thông tin tiếp tục mà máy chủ cung cấp. [Tham số liệt kê issue](https://docs.github.com/en/rest/issues/issues#list-repository-issues), [Cách sử dụng header Link](https://docs.github.com/en/rest/using-the-rest-api/using-pagination-in-the-rest-api)

**Endpoint REST đề xuất, giả định** `GET /repos/{owner}/{repo}/issues?limit=2&after={cursor}`. Lần đầu bỏ `after`. Máy chủ sắp xếp giảm dần theo cặp `(created_at, id)` và trả `next_cursor` dạng mã mờ nếu còn dữ liệu. Trang tiếp theo lấy các mục có khóa nhỏ hơn khóa của mục cuối trang trước với cùng bộ lọc. Chèn hoặc xóa mục trước mốc sẽ không làm dịch vị trí truy vấn tiếp theo. Cursor không tạo snapshot, nên các mục thay đổi bộ lọc trong lúc duyệt vẫn có thể bị bỏ sót. Cơ chế tương tự đã có trong GitHub GraphQL API qua `after` và `pageInfo.endCursor`. [Phân trang GitHub GraphQL](https://docs.github.com/en/graphql/guides/using-pagination-in-the-graphql-api)

## Request minh họa

Xem [examples/github-api.http](examples/github-api.http). Các khối chạy được là `GET` công khai. Ví dụ `POST`, `PATCH` và `PUT` được ghi dưới dạng chú thích để đọc. Khi kiểm tra phân trang, xem header `Link`; khi kiểm tra tham chiếu chéo, xem các trường `issue_url` và `comments_url`.
