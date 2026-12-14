import {useEffect, useRef, useState} from "react";
import {createPortal} from "react-dom";
import {useDialogFocus} from "./dialog-focus";
import {operatorRequestError} from "./http";
import {OwnerErrorNotice} from "./OwnerErrorNotice";
import {releaseHeaders} from "./release";

const route = "/api/owner/close-all";

interface Preview {
  account: {login: string; server: string; currency: string};
  count: number;
  snapshot: string;
}

interface Result {
  status: "CLOSED_ALL_VERIFIED" | "INCOMPLETE";
  requested_count: number;
  closed_count: number;
  remaining: string[] | null;
  positions: {ticket: string; symbol: string; status: string}[];
}

export function CloseAllDialog({onClose, onReadback}: {onClose: () => void; onReadback: () => void}) {
  const [preview, setPreview] = useState<Preview | null>(null);
  const [result, setResult] = useState<Result | null>(null);
  const [error, setError] = useState<Error | string>("");
  const [busy, setBusy] = useState(false);
  const submitted = useRef(false);
  const dialogRef = useDialogFocus<HTMLElement>({open: true, onClose, busy});

  useEffect(() => {
    const controller = new AbortController();
    void (async () => {
      try {
        const response = await fetch(route, {cache: "no-store", signal: AbortSignal.any([
          controller.signal, AbortSignal.timeout(12000),
        ])});
        const data = await response.json();
        if (!response.ok) throw operatorRequestError(data, response.status);
        if (!data?.account?.login || !data?.account?.server || !data?.account?.currency
            || !Number.isSafeInteger(data.count) || data.count < 0
            || !/^[0-9a-f]{64}$/.test(data.snapshot)) throw Error("CLOSE_ALL_POSITIONS_UNAVAILABLE");
        if (!controller.signal.aborted) setPreview(data);
      } catch (cause) {
        if (!controller.signal.aborted) setError(cause instanceof Error ? cause : "CLOSE_ALL_POSITIONS_UNAVAILABLE");
      }
    })();
    return () => controller.abort();
  }, []);

  const submit = async () => {
    if (!preview?.count || submitted.current) return;
    submitted.current = true;
    setBusy(true);
    setError("");
    try {
      const response = await fetch(route, {
        method: "POST", headers: {"Content-Type": "application/json", "X-Forex-AI-Action": "operator-v1", ...releaseHeaders},
        body: JSON.stringify({confirmation: "CLOSE ALL", snapshot: preview.snapshot}),
        signal: AbortSignal.timeout(105000),
      });
      const data = await response.json();
      const receipt = data?.result;
      if (!response.ok || data?.ok !== true) throw operatorRequestError(data, response.status, "CLOSE_ALL_OUTCOME_UNVERIFIED");
      if (!receipt || !["CLOSED_ALL_VERIFIED", "INCOMPLETE"].includes(receipt.status)
          || receipt.requested_count !== preview.count || !Number.isInteger(receipt.closed_count)
          || !Array.isArray(receipt.positions) || receipt.positions.length !== preview.count
          || !(receipt.remaining === null || Array.isArray(receipt.remaining))
          || (receipt.status === "CLOSED_ALL_VERIFIED" && (receipt.closed_count !== preview.count
              || receipt.remaining?.length !== 0))) throw Error("CLOSE_ALL_OUTCOME_UNVERIFIED");
      setResult(receipt);
    } catch (cause) {
      setError(cause instanceof Error && "status" in cause ? cause : "CLOSE_ALL_OUTCOME_UNVERIFIED");
    } finally {
      setBusy(false);
      onReadback();
    }
  };

  return createPortal(<div className="lc-overlay lc-close-all-overlay" role="presentation">
    <section ref={dialogRef} tabIndex={-1} className="lc-dialog lc-close-all-dialog" role="alertdialog"
      aria-modal="true" aria-label="Xác nhận CLOSE ALL">
      <div className="lc-panel-title">OWNER AUTHORIZATION</div>
      <h2>CLOSE ALL</h2>
      {!preview && !error && <p role="status">Đang kiểm tra vị thế tại broker…</p>}
      {preview && <>
        <p>Tài khoản <strong>{preview.account.login}</strong> · {preview.account.server} · {preview.account.currency}</p>
        {!result && <p>{preview.count > 0 ? `Đóng ${preview.count} vị thế đang mở, gồm cả lệnh tay và lệnh chiến lược.` : "Broker xác nhận không có vị thế đang mở."}</p>}
        {!result && preview.count > 0 && <p>Lệnh chờ và trạng thái ARM/KILL giữ nguyên; tài khoản có thể mở vị thế mới sau thao tác.</p>}
      </>}
      {error && <OwnerErrorNotice error={error} fallback="Chưa xác minh được kết quả CLOSE ALL. Kiểm tra vị thế tại broker."/>}
      {result && <div role="status">
        <p>{result.status === "CLOSED_ALL_VERIFIED" ? "Broker đã xác minh đóng hết vị thế." :
          `Đã xác minh đóng ${result.closed_count}/${result.requested_count} vị thế.`}</p>
        {result.remaining === null ? <p>Chưa xác minh được danh sách vị thế còn mở.</p> :
          result.remaining.length > 0 && <p>Vị thế còn mở: {result.remaining.join(", ")}</p>}
        {result.status === "INCOMPLETE" && <ul>{result.positions.filter(p => p.status !== "CLOSED_VERIFIED").map(p =>
          <li key={p.ticket}>#{p.ticket} {p.symbol} · {p.status === "UNVERIFIED" ? "Chưa xác minh" : p.status}</li>)}</ul>}
      </div>}
      <div className="lc-close-all-actions">
        <button type="button" className="lc-equity-refresh-btn" disabled={busy} onClick={onClose}>
          {submitted.current ? "Đóng" : "Hủy"}
        </button>
        {!result && !error && <button type="button" className="lc-equity-refresh-btn lc-equity-close-btn"
          disabled={!preview?.count || busy} onClick={() => void submit()}>
          {busy ? "ĐANG XÁC MINH…" : "CONFIRM CLOSE ALL"}
        </button>}
      </div>
    </section>
  </div>, document.body);
}
