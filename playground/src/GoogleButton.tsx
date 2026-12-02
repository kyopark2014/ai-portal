/** Cognito Hosted UI → Entra ID 로그인. 예전 Google GIS 버튼과 비슷한 크기·위치로 둔다. */
export default function LoginButton({ loginPath = "/api/auth/login" }: { loginPath?: string }) {
  return (
    <a className="ms-btn" href={loginPath} aria-label="Microsoft 계정으로 로그인">
      <svg className="ms-btn-logo" width="20" height="20" viewBox="0 0 21 21" aria-hidden="true">
        <rect x="1" y="1" width="9" height="9" fill="#f25022" />
        <rect x="11" y="1" width="9" height="9" fill="#7fba00" />
        <rect x="1" y="11" width="9" height="9" fill="#00a4ef" />
        <rect x="11" y="11" width="9" height="9" fill="#ffb900" />
      </svg>
      <span>Microsoft로 로그인</span>
    </a>
  );
}
