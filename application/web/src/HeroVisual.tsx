/** 로그인 히어로 오른쪽 2×2 비주얼 — 카탈로그 4종. */
const TILES = [
  {
    key: "prompt",
    title: "Prompt",
    blurb: "프롬프트 버전·테스트",
    accent: "#0f6e6a",
    art: (
      <svg viewBox="0 0 160 120" aria-hidden="true">
        <rect x="18" y="22" width="124" height="76" rx="10" fill="#fff" opacity=".92" />
        <rect x="32" y="38" width="72" height="8" rx="4" fill="#0f6e6a" opacity=".35" />
        <rect x="32" y="54" width="96" height="6" rx="3" fill="#0e1a24" opacity=".18" />
        <rect x="32" y="68" width="84" height="6" rx="3" fill="#0e1a24" opacity=".14" />
        <rect x="32" y="82" width="56" height="6" rx="3" fill="#0e1a24" opacity=".1" />
        <circle cx="128" cy="42" r="10" fill="#0f6e6a" opacity=".85" />
      </svg>
    ),
  },
  {
    key: "mcp",
    title: "MCP",
    blurb: "Gateway · 도구 연결",
    accent: "#b25f12",
    art: (
      <svg viewBox="0 0 160 120" aria-hidden="true">
        <circle cx="48" cy="60" r="18" fill="#fff" opacity=".9" />
        <circle cx="112" cy="42" r="14" fill="#fff" opacity=".85" />
        <circle cx="108" cy="84" r="14" fill="#fff" opacity=".85" />
        <path d="M64 54 L98 46 M64 66 L96 78" stroke="#b25f12" strokeWidth="3" strokeLinecap="round" opacity=".7" />
        <circle cx="48" cy="60" r="6" fill="#b25f12" />
        <circle cx="112" cy="42" r="5" fill="#b25f12" opacity=".8" />
        <circle cx="108" cy="84" r="5" fill="#b25f12" opacity=".8" />
      </svg>
    ),
  },
  {
    key: "agent",
    title: "Agent",
    blurb: "Harness · Runtime",
    accent: "#3a46b5",
    art: (
      <svg viewBox="0 0 160 120" aria-hidden="true">
        <rect x="46" y="28" width="68" height="64" rx="16" fill="#fff" opacity=".92" />
        <circle cx="80" cy="52" r="14" fill="#3a46b5" opacity=".2" />
        <circle cx="74" cy="50" r="3" fill="#3a46b5" />
        <circle cx="86" cy="50" r="3" fill="#3a46b5" />
        <path d="M72 62 Q80 70 88 62" fill="none" stroke="#3a46b5" strokeWidth="2.5" strokeLinecap="round" />
        <rect x="58" y="78" width="44" height="8" rx="4" fill="#3a46b5" opacity=".35" />
      </svg>
    ),
  },
  {
    key: "skill",
    title: "Skill",
    blurb: "스킬 패키지·공유",
    accent: "#b3261e",
    art: (
      <svg viewBox="0 0 160 120" aria-hidden="true">
        <path d="M42 30 h56 l20 20 v48 a8 8 0 0 1 -8 8 H42 a8 8 0 0 1 -8 -8 V38 a8 8 0 0 1 8 -8 z" fill="#fff" opacity=".92" />
        <path d="M98 30 v18 h20" fill="none" stroke="#b3261e" strokeWidth="3" opacity=".45" />
        <rect x="50" y="58" width="52" height="7" rx="3.5" fill="#b3261e" opacity=".3" />
        <rect x="50" y="72" width="40" height="6" rx="3" fill="#0e1a24" opacity=".14" />
        <rect x="50" y="86" width="46" height="6" rx="3" fill="#0e1a24" opacity=".1" />
      </svg>
    ),
  },
] as const;

export default function HeroVisual() {
  return (
    <div className="hero-mosaic" aria-hidden="true">
      {TILES.map((t) => (
        <figure key={t.key} className={`hero-tile hero-tile-${t.key}`} style={{ ["--tile" as string]: t.accent }}>
          <div className="hero-tile-art">{t.art}</div>
          <figcaption>
            <strong>{t.title}</strong>
            <span>{t.blurb}</span>
          </figcaption>
        </figure>
      ))}
    </div>
  );
}
