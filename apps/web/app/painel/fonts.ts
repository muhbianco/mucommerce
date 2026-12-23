import localFont from "next/font/local";

// As fontes do site MuhBianco, servidas pelo próprio app: o CSP do painel só aceita fonte de
// 'self', e o painel fica com a mesma cara da conta MuhBianco. Arquivo do repositório, e não
// `next/font/google`, pelo mesmo motivo da vitrine (ver `_store/fonts.ts`): em 23/12/2026 o
// download no build falhou em 2 de 3 tentativas. Subconjunto latino, versão variável.
export const bodyFont = localFont({
  src: "./fonts/manrope-latin.woff2",
  weight: "200 800",
  variable: "--panel-font-body",
  display: "swap",
});

export const displayFont = localFont({
  src: "./fonts/syne-latin.woff2",
  weight: "400 800",
  variable: "--panel-font-display",
  display: "swap",
});

export const panelFonts = `${bodyFont.variable} ${displayFont.variable}`;
