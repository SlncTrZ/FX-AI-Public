import assert from "node:assert/strict";
import test from "node:test";

import {isHttpError, operatorRequestError} from "../src/http.ts";
import {ownerErrorCode, ownerMessage} from "../src/owner-messages.ts";

test("operator sees readable text and retains the stable code", ()=>{
  const error=operatorRequestError({error:"AUTH_TOKEN_MISSING",message:"Không tìm thấy token trong cấu hình."},403);
  assert.equal(ownerMessage(error),"Không tìm thấy token trong cấu hình.");
  assert.equal(ownerErrorCode(error),"AUTH_TOKEN_MISSING");
  assert.equal(error.message,"AUTH_TOKEN_MISSING");
  assert.equal(isHttpError(error,403),true);
});

test("older APIs and unknown errors use safe fallbacks", ()=>{
  assert.equal(ownerMessage("Error: AUTH_TOKEN_MISSING"),"Không tìm thấy token trong cấu hình.");
  assert.equal(ownerMessage("UNRECOGNIZED_CODE","Chưa thể cập nhật."),"Chưa thể cập nhật.");
  assert.equal(ownerErrorCode("UNRECOGNIZED_CODE"),"UNRECOGNIZED_CODE");
  const untrusted="Exception: raw host and private values";
  assert.equal(ownerMessage(untrusted,"Chưa thể cập nhật."),"Chưa thể cập nhật.");
  assert.equal(ownerErrorCode(untrusted),undefined);
});

test("rollback retains both allowlisted codes and explains the cause", ()=>{
  const code="RELEASE_ROLLED_BACK:RELEASE_WORKER_DID_NOT_STOP";
  assert.equal(ownerErrorCode(code),code);
  assert.match(ownerMessage(code),/Đã quay về bản cũ.*dịch vụ đã dừng/);
  assert.equal(ownerErrorCode("RELEASE_ROLLED_BACK:raw worker detail"),"RELEASE_ROLLED_BACK");
});
