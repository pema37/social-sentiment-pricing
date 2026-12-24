// @vitest-environment node
// frontend/__tests__/theme-classes.test.ts
//
// BUG-901 (2026-12-21): every colour class in the source makes CSS.
//
// Tailwind 4 makes a colour class only for a colour its theme defines. Several pages and
// components styled with theme-token classes (bg-card, bg-background, text-muted-foreground,
// bg-primary, text-primary-foreground, bg-destructive, border-border, ring-ring, bg-accent...)
// that app/globals.css never defined, so they produced no CSS. Muted text was not muted, cards
// and inputs had no background, and primary and destructive buttons, such as "Run Autonomous
// Pipeline", had no fill. The price suggestion modal's overlay used bg-opacity-50, a Tailwind 3
// class that Tailwind 4 dropped, so it covered the page in solid black instead of dimming it.
//
// These tests compile app/globals.css as the build does. Then they check that each colour
// class found in app/, components/ and lib/ produces a rule, and that the token pairs the pages
// put text in are readable: WCAG AA, 4.5:1 (follow-up 2026-12-23: the failure boxes had 3.99:1,
// their messages at 80% opacity 3.52:1, and white on a hovered primary button 4.46:1).

import { readFileSync, readdirSync, statSync } from 'node:fs';
import { dirname, join, relative } from 'node:path';
import { describe, it, expect, beforeAll } from 'vitest';
import { compile } from 'tailwindcss';

const ROOT = join(__dirname, '..');
const STYLESHEET = join(ROOT, 'app', 'globals.css');
const SOURCES = ['app', 'components', 'lib'];
/** The pages and components that put text on token fills. */
const TOKEN_STYLED = [
  'app/(dashboard)/trends',
  'components/features/alerts/crisis',
  'components/features/analytics/market-intelligence',
  'components/features/competitors/launches',
  'components/features/pricing/visual',
];

/** A colour-like utility, after any variants (hover:, focus:, md:...), with an optional opacity. */
const COLOUR_CLASS =
  /(?<![\w-])(?:[a-z0-9-]+:)*((?:bg|text|border(?:-[trblxy])?|ring(?:-offset)?|outline|fill|stroke|from|to|via|divide|placeholder|decoration|shadow|accent|caret)-[a-z][a-z0-9-]*(?:\/[0-9]+)?)(?![\w-])/g;

type Build = (candidates: string[]) => string;

async function compileStylesheet(): Promise<Build> {
  const compiler = await compile(readFileSync(STYLESHEET, 'utf8'), {
    base: dirname(STYLESHEET),
    async loadStylesheet(id) {
      if (id !== 'tailwindcss') throw new Error(`app/globals.css imports ${id}, which this test cannot load`);
      const path = join(ROOT, 'node_modules', 'tailwindcss', 'index.css');
      return { path, base: dirname(path), content: readFileSync(path, 'utf8') };
    },
  });
  return (candidates) => compiler.build(candidates);
}

function sourceFiles(dir: string, found: string[] = []): string[] {
  for (const name of readdirSync(dir)) {
    if (name === 'node_modules' || name === '__tests__' || name.startsWith('.')) continue;
    const path = join(dir, name);
    if (statSync(path).isDirectory()) sourceFiles(path, found);
    else if (/\.(tsx?|jsx?)$/.test(name) && !/\.test\./.test(name)) found.push(path);
  }
  return found;
}

/** Each colour class in the source, with the files that use it. */
function colourClasses(): Map<string, string[]> {
  const classes = new Map<string, string[]>();
  for (const file of SOURCES.flatMap((dir) => sourceFiles(join(ROOT, dir)))) {
    const name = relative(ROOT, file);
    for (const match of readFileSync(file, 'utf8').matchAll(COLOUR_CLASS)) {
      const files = classes.get(match[1]) ?? [];
      if (!files.includes(name)) files.push(name);
      classes.set(match[1], files);
    }
  }
  return classes;
}

/** The selector Tailwind writes for a class: `.bg-primary\/90` for bg-primary/90. */
function selector(cls: string): string {
  return '.' + cls.replace(/[:/.]/g, (character) => `\\${character}`);
}

/** The declarations of one class's rule. */
function rule(css: string, cls: string): string {
  const start = css.indexOf(`${selector(cls)} {`);
  return start < 0 ? '' : css.slice(start, css.indexOf('}', start) + 1);
}

type Rgb = [number, number, number];

const PALETTE = readFileSync(join(ROOT, 'node_modules', 'tailwindcss', 'theme.css'), 'utf8');

/** The sRGB channels (0 to 1) of a colour of Tailwind's palette, which it writes in oklch. */
function paletteRgb(name: string): Rgb {
  if (name === 'white') return [1, 1, 1];
  const value = PALETTE.match(new RegExp(`--color-${name}: oklch\\(([\\d.]+)% ([\\d.]+) ([\\d.]+)\\)`));
  if (!value) throw new Error(`Tailwind's palette has no ${name}`);
  const lightness = Number(value[1]) / 100;
  const hue = (Number(value[3]) * Math.PI) / 180;
  const a = Number(value[2]) * Math.cos(hue);
  const b = Number(value[2]) * Math.sin(hue);
  const l = (lightness + 0.3963377774 * a + 0.2158037573 * b) ** 3;
  const m = (lightness - 0.1055613458 * a - 0.0638541728 * b) ** 3;
  const s = (lightness - 0.0894841775 * a - 1.291485548 * b) ** 3;
  const channel = (linear: number) => {
    const x = Math.min(1, Math.max(0, linear));
    return x <= 0.0031308 ? 12.92 * x : 1.055 * x ** (1 / 2.4) - 0.055;
  };
  return [
    channel(4.0767416621 * l - 3.3077115913 * m + 0.2309699292 * s),
    channel(-1.2684380046 * l + 2.6097574011 * m - 0.3413193965 * s),
    channel(-0.0041960863 * l - 0.7034186147 * m + 1.707614701 * s),
  ];
}

/** What a colour class paints on top of `under`: its palette colour, at its opacity (/10). */
function painted(build: Build, cls: string, under: Rgb): Rgb {
  const name = rule(build([cls]), cls).match(/var\(--color-([a-z]+(?:-\d+)?)\)/)?.[1];
  if (!name) throw new Error(`${cls} makes no palette colour`);
  const alpha = Number(cls.split('/')[1] ?? 100) / 100;
  const [r, g, b] = paletteRgb(name);
  return [r * alpha + under[0] * (1 - alpha), g * alpha + under[1] * (1 - alpha), b * alpha + under[2] * (1 - alpha)];
}

function luminance(colour: Rgb): number {
  const [r, g, b] = colour.map((x) => (x <= 0.04045 ? x / 12.92 : ((x + 0.055) / 1.055) ** 2.4));
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}

/** WCAG contrast of a text class on a background class, on whichever page background is worse. */
function contrast(build: Build, text: string, background: string): number {
  return Math.min(
    ...['white', 'gray-50'].map((page) => {
      const fill = painted(build, background, paletteRgb(page));
      const [dark, light] = [luminance(fill), luminance(painted(build, text, fill))].sort((x, y) => x - y);
      return (light + 0.05) / (dark + 0.05);
    }),
  );
}

describe('colour classes (BUG-901)', () => {
  let build: Build;
  let classes: Map<string, string[]>;

  beforeAll(async () => {
    build = await compileStylesheet();
    classes = colourClasses();
  });

  it('finds the theme-token classes the pages use', () => {
    for (const cls of [
      'bg-card',
      'text-muted-foreground',
      'bg-primary',
      'text-primary-foreground',
      'bg-destructive',
      'ring-ring',
      'border-border',
      'bg-accent',
    ]) {
      expect(classes.has(cls), cls).toBe(true);
    }
  });

  it('makes CSS for every colour class in app/, components/ and lib/', () => {
    const css = build([...classes.keys()]);
    const missing = [...classes]
      .filter(([cls]) => rule(css, cls) === '')
      .map(([cls, files]) => `${cls} (${files.join(', ')})`);

    expect(missing).toEqual([]);
  });

  it('gives the tokens the palette colours of the shared components', () => {
    const css = build([
      'bg-primary',
      'text-primary-foreground',
      'bg-destructive',
      'focus:ring-ring',
      'text-muted-foreground',
      'bg-card',
      'border-border',
    ]);

    expect(rule(css, 'bg-primary')).toContain('var(--color-blue-600)');
    expect(rule(css, 'text-primary-foreground')).toContain('var(--color-white)');
    expect(rule(css, 'bg-destructive')).toContain('var(--color-red-700)');
    expect(css).toMatch(/\.focus\\:ring-ring \{[^}]*--tw-ring-color: var\(--color-blue-500\)/);
    expect(rule(css, 'text-muted-foreground')).toContain('var(--color-gray-600)');
    expect(rule(css, 'bg-card')).toContain('var(--color-white)');
    expect(rule(css, 'border-border')).toContain('var(--color-gray-200)');
  });

  it('computes the contrast WCAG gives for known pairs', () => {
    expect(contrast(build, 'text-white', 'bg-white')).toBeCloseTo(1, 5);
    // #6a7282 on #f3f4f6, #ffffff on #155dfc
    expect(contrast(build, 'text-gray-500', 'bg-gray-100')).toBeCloseTo(4.39, 1);
    expect(contrast(build, 'text-white', 'bg-blue-600')).toBeCloseTo(5.26, 1);
  });

  it.each([
    ['text-destructive', 'bg-destructive/10'], // the failure boxes (role="alert")
    ['text-destructive', 'bg-destructive/5'],
    ['text-destructive', 'bg-card'],
    ['text-destructive-foreground', 'bg-destructive'],
    ['text-destructive-foreground', 'bg-destructive/90'],
    ['text-muted-foreground', 'bg-muted'], // chips, the pending status
    ['text-muted-foreground', 'bg-muted/50'],
    ['text-muted-foreground', 'bg-muted/30'],
    ['text-muted-foreground', 'bg-accent'],
    ['text-muted-foreground', 'bg-card'],
    ['text-foreground', 'bg-background'],
    ['text-primary-foreground', 'bg-primary'],
    ['text-primary', 'bg-card'],
  ])('keeps %s readable on %s (WCAG AA)', (text, background) => {
    expect(contrast(build, text, background)).toBeGreaterThanOrEqual(4.5);
  });

  it.each(TOKEN_STYLED)('keeps the text of %s readable, also on a hovered button (WCAG AA)', (folder) => {
    const pairs: [string, string][] = [];
    for (const file of sourceFiles(join(ROOT, folder))) {
      for (const [, literal] of readFileSync(file, 'utf8').matchAll(/"([^"\n]*)"/g)) {
        const names = literal.split(/\s+/).map((name) => name.replace(/^hover:/, ''));
        const texts = names.filter((name) => /^text-[a-z-]*(foreground|destructive|primary)/.test(name));
        const fills = names.filter((name) => /^bg-/.test(name));
        for (const text of texts) for (const fill of fills) pairs.push([text, fill]);
      }
    }

    expect(pairs.length).toBeGreaterThanOrEqual(2);
    const unreadable = pairs
      .map(([text, fill]) => ({ text, fill, ratio: contrast(build, text, fill) }))
      .filter(({ ratio }) => ratio < 4.5);
    expect(unreadable).toEqual([]);
  });

  it('dims the page behind the price suggestion modal at half strength', () => {
    const modal = readFileSync(join(ROOT, 'components', 'features', 'products', 'PriceSuggestionModal.tsx'), 'utf8');

    expect(modal).toContain('fixed inset-0 bg-black/50');
    expect(rule(build(['bg-black/50']), 'bg-black/50')).toContain('50%');
  });
});
