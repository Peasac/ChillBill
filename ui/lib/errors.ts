export type ErrorCode =
  | "unreachable" // the request never got to the gate
  | "no_answer" // it may have arrived, so the outcome of a write is unknown
  | "not_found"
  | "conflict"
  | "invalid"
  | "forbidden"
  | "gate_error"
  | "bad_response";

export interface ErrorBody {
  error: { code: ErrorCode; message: string };
}

export class GateError extends Error {
  readonly code: ErrorCode;
  readonly status: number;

  constructor(code: ErrorCode, status: number, message: string) {
    super(message);
    this.code = code;
    this.status = status;
  }

  toBody(): ErrorBody {
    return { error: { code: this.code, message: this.message } };
  }
}
