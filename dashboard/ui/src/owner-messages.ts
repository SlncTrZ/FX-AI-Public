const defaultOwnerMessage = "Không thể thực hiện thao tác này lúc này.";
const reloadMessage = "Không xác minh được phiên bản hiện tại. Hãy tải lại trang.";
const exposureMessage = "Tài khoản còn vị thế hoặc lệnh chờ.";

const messages: Readonly<Record<string, string>> = {
  AUTH_TOKEN_MISSING: "Không tìm thấy token trong cấu hình.",
  CONTROL_TOKEN_REQUIRED: "Cần xác thực quyền điều khiển.",
  ORIGIN_OR_CSRF_CHECK_FAILED: "Không xác minh được yêu cầu từ trình duyệt.",
  UNTRUSTED_HOST: "Địa chỉ truy cập này không được phép điều khiển.",
  CONTROL_UNAVAILABLE: defaultOwnerMessage,
  EXECUTION_WORKER_FAILED: "Tiến trình xử lý lệnh gặp lỗi. Hãy kiểm tra trạng thái lệnh trước khi thử lại.",
  CONTROL_NOT_ACKNOWLEDGED: "Chưa xác nhận được kết quả điều khiển.",
  CONTROL_DATABASE_MISSING: "Không tìm thấy cơ sở dữ liệu điều khiển.",
  READ_UNAVAILABLE: "Không đọc được trạng thái hiện tại.",
  STATE_MISMATCH_AFTER_ACTION: "Trạng thái hiện tại không khớp với yêu cầu.",
  INVALID_ACTION: "Thao tác không hợp lệ.",
  INVALID_JSON: "Dữ liệu yêu cầu không hợp lệ.",
  INVALID_PAYLOAD: "Dữ liệu yêu cầu không hợp lệ.",
  RELEASE_MISMATCH_RELOAD_REQUIRED: reloadMessage,
  RELEASE_BUNDLE_MISSING: "Không tìm thấy gói phát hành đang chạy.",
  RELEASE_IDENTITY_MISSING: "Không xác định được phiên bản đang chạy.",
  RELEASE_IDENTITY_UNTAGGED: "Phiên bản đang chạy chưa có thẻ phát hành.",
  RELEASE_CUTOVER_IN_PROGRESS: "Hệ thống đang chuyển phiên bản.",
  CLOSE_ALL_POSITIONS_UNAVAILABLE: "Không xác minh được danh sách vị thế của tài khoản đã liên kết.",
  CLOSE_ALL_OUTCOME_UNVERIFIED: "Chưa xác minh được kết quả CLOSE ALL. Hãy kiểm tra vị thế tại broker.",
  RELEASE_SCHEDULED_WORKERS_DRAIN_TIMEOUT: "Có dịch vụ chưa dừng kịp để chuyển phiên bản.",
  RELEASE_WORKER_DID_NOT_STOP: "Chưa xác nhận được dịch vụ đã dừng.",
  RELEASE_WORKER_IMPORT_PATH_MISMATCH: "Dịch vụ đang nạp mã từ sai bản cài.",
  RELEASE_WORKER_NOT_RESTARTED: "Chưa xác nhận được dịch vụ đã khởi động lại.",
  RELEASE_WORKER_PATH_MISMATCH: "Dịch vụ đang chạy từ sai bản cài.",
  RELEASE_WORKER_PID_MISSING: "Không tìm thấy tiến trình của dịch vụ đã khởi động.",
  RELEASE_WORKER_VENV_MISMATCH: "Dịch vụ đang dùng sai môi trường Python.",
  RELEASE_FENCED_PRE_SWITCH_RECOVERY_FAILED: "Không khôi phục được dịch vụ. Hệ thống vẫn khóa bảo trì.",
  RELEASE_FENCED_ROLLBACK_FAILED: "Không thể quay về bản cũ. Hệ thống vẫn khóa bảo trì.",
  RELEASE_ROLLED_BACK: "Cập nhật không thành công. Đã quay về bản cũ.",

  PREFLIGHT: "Chưa đủ điều kiện để bật giao dịch.",
  PRECHECK_BLOCKED: "Chưa đủ điều kiện để bật giao dịch.",
  BROKER_PREFLIGHT_UNAVAILABLE: "Không kiểm tra được điều kiện giao dịch với broker.",
  MT5_CONNECT_FAILED: "Không kết nối được với MT5.",
  MT5_NOT_CONNECTED: "Chưa kết nối với MT5.",
  MT5_ACCOUNT_VERIFICATION_FAILED: "Không xác minh được tài khoản MT5.",
  MT5_ACCOUNT_UNAVAILABLE: "Không đọc được thông tin tài khoản MT5.",
  MT5_TRADING_PERMISSION_BLOCKED: "Chưa xác nhận quyền giao dịch tự động trên MT5.",
  TRADE_ALLOWED_NOT_ALLOWED: "Chưa xác nhận MT5 cho phép giao dịch.",
  CONNECTED_NOT_ALLOWED: "Chưa xác nhận kết nối với MT5.",
  ACCOUNT_TRADE_ALLOWED_NOT_ALLOWED: "Chưa xác nhận tài khoản MT5 có quyền giao dịch.",
  ACCOUNT_TRADE_EXPERT_NOT_ALLOWED: "Chưa xác nhận tài khoản MT5 cho phép giao dịch tự động.",
  ACCOUNT_BOUND_NOT_ALLOWED: "Chưa xác nhận tài khoản MT5 đã được liên kết.",
  TERMINAL_READINESS_STALE: "Thông tin trạng thái MT5 đã quá cũ.",
  TERMINAL_READINESS_UNKNOWN: "Chưa có thông tin xác nhận trạng thái MT5.",
  PYTHON_TRADE_API_UNAVAILABLE: "Chưa xác nhận API giao dịch Python của MT5 khả dụng.",
  OPERATOR_CONTROL_BLOCKED: "Trạng thái điều khiển hiện tại chưa cho phép gửi lệnh mới.",
  EXECUTION_DISABLED: "Tính năng gửi lệnh đang tắt.",
  MAINTENANCE_MODE: "Hệ thống đang ở chế độ bảo trì.",
  RISK_PROFILE_BLOCKED: "Cấu hình rủi ro hiện tại không cho phép bật giao dịch.",
  SAFETY_KILL_REQUIRES_OFFLINE_RESET: "Cần gỡ khóa an toàn ngoài bảng điều khiển.",
  MANUAL_SAFETY_LOCK_ACTIVE: "Khóa an toàn đang bật.",
  ALREADY_ARMED: "Hệ thống đã ở trạng thái ARM.",
  ALREADY_DISARMED: "Hệ thống đã ở trạng thái DISARM.",
  KILL_ALREADY_ACTIVE: "Chế độ dừng khẩn cấp đang bật.",
  KILL_NOT_ACTIVE: "Chế độ dừng khẩn cấp không bật.",
  CONFIRM_ARM: "Cần xác nhận bật giao dịch (ARM).",
  CONFIRM_DISARM: "Cần xác nhận tắt giao dịch (DISARM).",
  CONFIRM_KILL: "Cần xác nhận dừng khẩn cấp.",
  CONFIRM_UNKILL: "Cần xác nhận gỡ chế độ dừng khẩn cấp.",
  STRATEGY_CONTROL_UNAVAILABLE: "Chưa đọc được cấu hình chiến lược.",
  STRATEGY_CONFIG_UNAVAILABLE: "Chưa đọc được cấu hình chiến lược.",
  STRATEGY_REVISION_CONFLICT: "Cấu hình chiến lược đã thay đổi. Hãy tải lại trang.",
  STRATEGY_CONFIG_PENDING_WORKER_ACK: "Worker chưa xác nhận cấu hình chiến lược hiện tại.",
  STRATEGY_WORKERS_INCOMPATIBLE: "Worker không tương thích với cấu hình chiến lược hiện tại.",
  WORKER_ACK_REQUIRED: "Cần worker xác nhận cấu hình.",
  ACTUAL_FILL_RISK_RECONCILIATION_REQUIRED: "Cần đối soát rủi ro của lệnh đã khớp.",
  PROTECTION_RECONCILIATION_REQUIRED: "Cần đối soát cấu hình bảo vệ vị thế.",

  RESET_FAILED: "Chưa xác nhận được kết quả đặt lại phiên giao dịch.",
  CONFIRM_RESET_SESSION: "Cần xác nhận đặt lại phiên giao dịch.",
  RESET_CONFIG_ISOLATION_VIOLATION: "Cần đặt lại phiên riêng với thao tác đổi cấu hình.",
  RESET_ACCOUNT_IDENTITY_UNAVAILABLE: "Không xác định được tài khoản để đặt lại phiên.",
  MT5_ACCOUNT_IDENTITY_UNAVAILABLE: "Không xác định được tài khoản MT5.",
  EXPECTED_ACCOUNT_MISMATCH: "Tài khoản hiện tại không khớp với tài khoản đã chọn.",
  MT5_ACCOUNT_CHANGED: "Tài khoản MT5 đã thay đổi. Hãy kiểm tra lại tài khoản.",
  RESET_ACK_ACCOUNT_MISMATCH: "Kết quả đặt lại phiên không khớp với tài khoản đã chọn.",
  RESET_OPERATION_STORAGE_INVALID: "Không đọc được yêu cầu đặt lại phiên đã lưu.",
  INVALID_RESET_REQUEST_ID: "Mã yêu cầu đặt lại phiên không hợp lệ.",
  INVALID_EXPECTED_ACCOUNT: "Thông tin tài khoản cần xác nhận không hợp lệ.",
  INVALID_ACCOUNT_BALANCE: "Số dư tài khoản không hợp lệ.",
  SESSION_RESET_EXECUTION_IN_FLIGHT: "Còn giao dịch đang được xử lý.",
  SESSION_RESET_REQUIRES_FLAT_ACCOUNT: exposureMessage,
  MT5_EXPOSURE_VERIFICATION_FAILED: "Không xác minh được vị thế và lệnh chờ trên MT5.",
  SESSION_RESET_VERIFICATION_FAILED: "Chưa xác minh được kết quả đặt lại phiên giao dịch.",

  AUTO_UPDATE_STATUS_UNAVAILABLE: "Không đọc được trạng thái cập nhật tự động.",
  AUTO_UPDATE_CONTROL_FAILED: "Chưa xác nhận được thay đổi lịch cập nhật.",
  UPDATE_NOW_FAILED: "Chưa xác nhận được yêu cầu cập nhật ngay.",
  UPDATE_OUTCOME_UNVERIFIED: "Chưa xác minh được kết quả cập nhật trong thời hạn theo dõi; không dùng receipt cũ.",
  AUTO_UPDATE_REQUEST_INVALID: "Yêu cầu cập nhật không hợp lệ.",
  AUTO_UPDATE_UNSUPPORTED_PLATFORM: "Môi trường này không hỗ trợ điều khiển cập nhật tự động.",
  AUTO_UPDATE_UNIT_SYMLINK_FORBIDDEN: "Cấu hình dịch vụ cập nhật không được dùng liên kết tượng trưng.",
  AUTO_UPDATE_UNITS_MISSING: "Thiếu cấu hình dịch vụ hoặc lịch cập nhật.",
  AUTO_UPDATE_DAEMON_RELOAD_FAILED: "Không nạp lại được cấu hình dịch vụ cập nhật.",
  AUTO_UPDATE_START_FAILED: "Không khởi động được dịch vụ cập nhật.",
  AUTO_UPDATE_ENABLE_FAILED: "Không bật được lịch cập nhật tự động.",
  AUTO_UPDATE_DISABLE_FAILED: "Không tắt được lịch cập nhật tự động.",
  GITHUB_RELEASE_TOKEN_MISSING: "Thiếu token để truy cập bản phát hành trên GitHub.",
  UPDATE_ALREADY_IN_PROGRESS: "Một lần cập nhật đang chạy.",
  SCHEDULED_UPDATE_CHANNEL_INVALID: "Cấu hình kênh cập nhật không hợp lệ.",
  SCHEDULED_GITHUB_CREDENTIAL_PERMISSIONS_UNSAFE: "Quyền truy cập tệp token GitHub không an toàn.",
  SCHEDULED_GITHUB_CREDENTIAL_MISSING_OR_INVALID: "Thiếu token GitHub hoặc token không hợp lệ.",
  SCHEDULED_RELEASE_NOT_STABLE: "Bản phát hành chưa phải là bản ổn định.",
  SCHEDULED_TAG_NOT_ANNOTATED: "Thẻ phát hành không có chú thích hợp lệ.",
  SCHEDULED_RELEASE_ASSETS_INVALID: "Tệp của bản phát hành bị thiếu hoặc không hợp lệ.",
  SCHEDULED_REMOTE_TAG_LOOKUP_FAILED: "Không tra được thẻ phát hành trên GitHub.",
  SCHEDULED_RELEASE_LOOKUP_FAILED: "Không tra được bản phát hành trên GitHub.",
  SCHEDULED_ASSET_DOWNLOAD_FAILED: "Không tải được tệp cập nhật.",
  SCHEDULED_ASSET_SIZE_MISMATCH: "Kích thước tệp tải về không khớp với bản phát hành.",
  SCHEDULED_POLICY_MISSING: "Không tìm thấy tệp chính sách cần cho bản cập nhật.",
  SCHEDULED_STAGING_COLLISION: "Thư mục chuẩn bị bản cập nhật đã tồn tại.",
  SCHEDULED_ACTIVE_BUNDLE_UNVERIFIED: "Không xác minh được bản đang chạy.",
  SCHEDULED_ACTIVE_LOCAL_HOTFIX_REVIEW_REQUIRED: "Cần kiểm tra bản vá cục bộ trước khi cập nhật.",
  SCHEDULED_RELEASE_READBACK_MISMATCH: "Phiên bản đang chạy không khớp với bản cập nhật yêu cầu.",
  SCHEDULED_UPDATE_FAILED: "Không thể hoàn tất cập nhật.",
  SCHEDULED_UPDATE_UNRESOLVED_EXECUTION: "Còn giao dịch chưa được đối soát.",
  SCHEDULED_UPDATE_JOURNAL_UNAVAILABLE: "Không đọc được nhật ký giao dịch để kiểm tra cập nhật.",
  SCHEDULED_UPDATE_BROKER_UNVERIFIED: "Không xác minh được tài khoản hoặc trạng thái giao dịch tại broker.",
  SCHEDULED_UPDATE_DEMO_REQUIRED: "Cập nhật theo lịch chỉ hỗ trợ tài khoản demo.",
  SCHEDULED_UPDATE_BROKER_EXPOSURE: exposureMessage,
  UPDATE_DECISION_INVALID: "Không xác định được có thể cập nhật hay không.",
  UPDATE_EXISTING_INSTALL_REQUIRED: "Cần bản cài sẵn để thực hiện cập nhật.",
  UPDATE_IMMUTABLE_TAG_CONFLICT: "Thẻ trùng phiên bản nhưng trỏ đến mã nguồn khác.",
  UPDATE_TAG_INVALID: "Thẻ phiên bản cập nhật không hợp lệ.",
  UPDATE_SHA_INVALID: "Mã kiểm tra của bản cập nhật không hợp lệ.",
  UPDATE_RECOVERY_REQUIRED: "Cần khôi phục lần chuyển phiên bản trước khi cập nhật tiếp.",
  UPDATE_ALIAS_BROKEN: "Không tìm thấy đích của liên kết đến bản cài hiện tại.",
  UPDATE_COMPONENTS_OUT_OF_SYNC: "Các thành phần đang chạy không cùng phiên bản.",
  UPDATE_VENV_UNAVAILABLE: "Không tìm thấy môi trường Python của bản cài hiện tại.",
  UPDATE_ACTIVE_RELEASE_UNVERIFIED: "Không xác minh được bản đang chạy.",
  UPDATE_ACTIVE_RELEASE_MISMATCH: "Thông tin phiên bản không khớp với bản đang chạy.",
  UPDATE_DOWNGRADE_REFUSED: "Không thể dùng bản cũ hơn để cập nhật.",

  INVALID_SERVICE_CONTROL_PAYLOAD: "Yêu cầu điều khiển dịch vụ không hợp lệ.",
  SERVICE_UNIT_NOT_ALLOWED: "Dịch vụ này không được quản lý từ bảng điều khiển.",
  SERVICE_ACTION_NOT_ALLOWED: "Dịch vụ này không hỗ trợ thao tác đã chọn.",
  SERVICE_CONTROL_TIMEOUT: "Quá thời gian chờ xác nhận trạng thái dịch vụ.",
  EXECUTION_SWITCH_CONFIRMATION_REQUIRED: "Cần xác nhận thay đổi quyền gửi lệnh.",
  EXECUTION_SWITCH_REQUIRES_DISARM: "Cần DISARM trước khi đổi quyền gửi lệnh.",
  EXECUTION_SWITCH_REQUEST_INVALID: "Yêu cầu thay đổi quyền gửi lệnh không hợp lệ.",
  SETTINGS_REVISION_CONFLICT: "Cấu hình đã thay đổi. Hãy tải lại trang.",
  SETTINGS_DISARM_REQUIRED: "Cần DISARM trước khi thay đổi cấu hình.",
  SETTINGS_READBACK_REQUIRED: "Cần tải lại cấu hình trước khi lưu tiếp; không dùng revision cũ.",
  SETTINGS_CONFIG_MISSING: "Không tìm thấy tệp cấu hình.",
  SETTINGS_CONFIG_UNREADABLE: "Không đọc được tệp cấu hình.",
  SETTINGS_CONFIG_INVALID: "Tệp cấu hình không hợp lệ.",
  MT5_LOGIN_FAILED: "Không đăng nhập được vào MT5.",
  MT5_LOGIN_INVALID: "Số tài khoản MT5 không hợp lệ.",
  MT5_SERVER_REQUIRED: "Cần nhập máy chủ MT5.",
  MT5_SERVER_INVALID: "Máy chủ MT5 không hợp lệ.",
  MT5_PASSWORD_REQUIRED: "Cần nhập mật khẩu MT5.",
  MT5_PASSWORD_INVALID: "Mật khẩu MT5 không hợp lệ.",
  ARMED_SWITCH_BLOCKED: "Cần DISARM trước khi đổi tài khoản MT5.",
  MT5_SWITCH_DISARM_REQUIRED: "Cần DISARM trước khi đổi tài khoản MT5.",
  MT5_SWITCH_REQUEST_CONFLICT: "Yêu cầu chuyển tài khoản này gắn với tài khoản hoặc hợp đồng broker khác. Giữ yêu cầu cũ và kiểm tra lại; không tạo lần chuyển mới.",
  MT5_SWITCH_REQUEST_ID_CONFLICT: "Yêu cầu chuyển tài khoản này gắn với tài khoản hoặc hợp đồng broker khác. Giữ yêu cầu cũ và kiểm tra lại; không tạo lần chuyển mới.",
  MT5_SWITCH_REQUEST_ID_INVALID: "Mã yêu cầu chuyển tài khoản không hợp lệ.",
  MT5_SWITCH_OUTCOME_UNVERIFIED: "Chưa xác minh được kết quả chuyển tài khoản. Giữ yêu cầu chờ và kiểm tra lại; không tạo lần chuyển mới.",
  SWITCH_OPERATION_DESTINATION_CHANGED: "Hợp đồng broker đã thay đổi so với yêu cầu đã gửi; không gửi lần hai.",
  SWITCH_OPERATION_STORAGE_INVALID: "Không đọc được yêu cầu chuyển tài khoản đã lưu; chưa gửi thao tác.",
  SWITCH_ACK_FINGERPRINT_MISMATCH: "Phản hồi chuyển tài khoản không khớp tài khoản đích; giữ yêu cầu chờ.",
  SWITCH_ACK_STATUS_UNVERIFIED: "Phản hồi chuyển tài khoản chưa xác nhận thành công; giữ yêu cầu chờ.",
  MT5_BIND_DISARM_REQUIRED: "Cần DISARM trước khi liên kết tài khoản MT5.",
  SWITCH_REQUIRES_FLAT_ACCOUNT: exposureMessage,
  MT5_ALGO_TRADING_TOGGLE_FAILED: "Chưa xác nhận được thay đổi quyền Algo Trading.",
  MT5_ALGO_TRADING_TARGET_UNSUPPORTED: "Nền tảng hoặc cấu hình MT5 hiện tại chưa hỗ trợ đổi Algo Trading từ dashboard; hãy đổi thủ công trên đúng terminal MT5.",
  MT5_ALGO_TRADING_TARGET_UNAVAILABLE: "Không tìm thấy cửa sổ terminal MT5 khớp đúng phiên đang kết nối; chưa thay đổi Algo Trading.",
  MT5_ALGO_TRADING_TARGET_AMBIGUOUS: "Có nhiều cửa sổ MT5 cùng tiến trình; chưa gửi thao tác để tránh đổi nhầm terminal.",
  MT5_ALGO_TRADING_TARGET_CHANGED: "Terminal MT5 đã đổi trong lúc thao tác; chưa xác nhận thay đổi Algo Trading.",
  MT5_ALGO_TRADING_FOCUS_FAILED: "Không đưa được đúng cửa sổ terminal MT5 lên trước; chưa thay đổi Algo Trading.",
  MT5_ALGO_TRADING_SESSION_UNAVAILABLE: "Không xác minh được tài khoản MT5 đang kết nối trước khi đổi Algo Trading.",
  MT5_ALGO_TRADING_SESSION_CHANGED: "Tài khoản MT5 đã thay đổi trong lúc thao tác; chưa xác nhận thay đổi Algo Trading.",
  MT5_ALGO_TRADING_STATE_CHANGED: "Trạng thái Algo Trading đã đổi trước khi gửi thao tác; tải lại trạng thái.",
  MT5_ALGO_TRADING_API_DISABLED: "MT5 đang chặn Trade API nên không thể bật giao dịch tự động từ dashboard.",
  MT5_ALGO_TRADING_TERMINAL_DISCONNECTED: "Terminal MT5 chưa kết nối; chưa thể bật Algo Trading.",
  MT5_ALGO_TRADING_DRIVER_UNAVAILABLE: "Không điều khiển được terminal MT5 qua kết nối tin cậy hiện tại; chưa thay đổi Algo Trading.",
  MT5_ALGO_TRADING_KEYBOARD_BUSY: "Bàn phím đang bận hoặc phím bổ trợ bị giữ nên chưa gửi phím tắt Algo Trading; thả phím và thử lại.",
  MT5_ALGO_TRADING_BUSY: "Đang có thao tác đổi Algo Trading khác; chưa gửi thao tác trùng.",
  TELEGRAM_BOT_TOKEN_INVALID: "Token bot Telegram không hợp lệ.",
  TELEGRAM_BOT_CHAT_ID_INVALID: "ID cuộc trò chuyện Telegram không hợp lệ.",
  PROVIDER_ENDPOINT_INVALID: "Địa chỉ dịch vụ AI không hợp lệ.",
  PROVIDER_MODEL_INVALID: "Tên mô hình AI không hợp lệ.",
  PROVIDER_API_KEY_INVALID: "Khóa API không hợp lệ.",
  PROVIDER_ENDPOINT_AND_MODEL_REQUIRED: "Cần nhập địa chỉ dịch vụ và tên mô hình AI.",
};

function errorProperties(value: unknown): { code?: unknown; humanMessage?: unknown } {
  return typeof value === "object" && value !== null ? value : {};
}

function safeCode(value: unknown): string | undefined {
  if (typeof value !== "string") return undefined;

  const text = value.trim().replace(/^Error:\s*/, "");
  if (text === "RELEASE CHANGED · RELOAD THE PAGE") return "RELEASE_MISMATCH_RELOAD_REQUIRED";

  const recovery = splitRecoveryCode(text);
  if (recovery) return recovery.join(":");

  // Only these documented reasons carry details after a colon. Never return those details.
  const composite = /^(PREFLIGHT|SCHEDULED_POLICY_MISSING|MT5_LOGIN_FAILED|ACTUAL_FILL_RISK_RECONCILIATION_REQUIRED|PROTECTION_RECONCILIATION_REQUIRED|RELEASE_WORKER_DID_NOT_STOP|RELEASE_FENCED_ROLLBACK_FAILED|RELEASE_ROLLED_BACK):/.exec(text);
  const code = composite?.[1] ?? text;
  if (code.length > 96) return undefined;
  return Object.hasOwn(messages, code) || /^[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+$/.test(code)
    ? code
    : undefined;
}

function splitRecoveryCode(text: string): [string, string] | undefined {
  const parts = text.split(":");
  if (parts.length !== 2) return undefined;
  const [root, cause] = parts;
  if ((root === "RELEASE_ROLLED_BACK" || root === "RELEASE_FENCED_ROLLBACK_FAILED")
      && (cause.startsWith("RELEASE_WORKER_") || cause === "RELEASE_SCHEDULED_WORKERS_DRAIN_TIMEOUT")
      && Object.hasOwn(messages, cause)) return [root, cause];
  return undefined;
}

export function ownerErrorCode(value: unknown): string | undefined {
  return safeCode(errorProperties(value).code) ?? safeCode(value instanceof Error ? value.message : value);
}

export function ownerMessage(value: unknown, fallback = defaultOwnerMessage): string {
  const humanMessage = errorProperties(value).humanMessage;
  if (typeof humanMessage === "string" && humanMessage.length <= 1024) {
    // The UI renders this as text. Keep it to one short line and discard invisible controls.
    const text = humanMessage
      .replace(/[\u0000-\u001F\u007F-\u009F\s]+/g, " ")
      .replace(/[\u061C\u200B-\u200F\u202A-\u202E\u2060-\u206F]/g, "")
      .trim();
    if (text && text.length <= 240 && !safeCode(text)) return text;
  }

  const code = ownerErrorCode(value);
  const recovery = code && splitRecoveryCode(code);
  if (recovery) return recovery.map(part => messages[part]).join(" ");
  return code && Object.hasOwn(messages, code) ? messages[code] : fallback;
}
