import {ownerErrorCode, ownerMessage} from "./owner-messages";

export function OwnerErrorNotice({error, fallback, className}: {error: unknown; fallback?: string; className?: string}) {
  const code = ownerErrorCode(error);
  return <div className={className??"lc-owner-error"}>
    <p role="alert">{ownerMessage(error, fallback)}</p>
    {code && <details><summary>Chi tiết lỗi</summary><code>{code}</code></details>}
  </div>;
}
