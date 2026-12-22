export type ErrorCode =
  | "unreachable" // the request never got to the gate
  | "no_answer" // it may have arrived, so the outcome of a write is unknown
  | "not_found"
  | "conflict"
  | "invalid"
  | "forbidden"
  | "login_required" // neither logged in nor in a sandbox
  | "sandbox_ended"
  | "refused" // a limit or a cap; `reason` names it
  | "gate_error"
  | "bad_response";

export interface ErrorBody {
  error: { code: ErrorCode; message: string };
}

export class GateError extends Error {
  readonly code: ErrorCode;
  readonly status: number;
  /** The gate's own code for a refusal, explained in `lib/public.ts`. */
  readonly reason: string | null;

  constructor(code: ErrorCode, status: number, message: string, reason: string | null = null) {
    super(message);
    this.code = code;
    this.status = status;
    this.reason = reason;
  }

  toBody(): ErrorBody {
    return { error: { code: this.code, message: this.message } };
  }
}
