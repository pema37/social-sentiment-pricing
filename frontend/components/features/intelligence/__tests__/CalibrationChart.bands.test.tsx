// frontend/components/features/intelligence/__tests__/CalibrationChart.bands.test.tsx
//
// BUG-109: CalibrationChart read `confidence_bands` through `as unknown as CalibrationBand[]`,
// so whatever the API sent was plotted as if it had the right shape. The OpenAPI type of an
// entry is `{ [key: string]: unknown }`; the backend (backend/api/v1/routes/intelligence.py,
// _get_calibration_reports) sends `{ band: '0.7-0.8', predicted: 0.75, actual: 0.68, count: 42 }`.
// Entries are now checked one by one, and entries without that shape are left out.

import { describe, it, expect } from 'vitest';
import { render, screen } from '@testing-library/react';
import { CalibrationChart, parseCalibrationBands } from '@/components/features/intelligence/CalibrationChart';
import type { CalibrationBand, CalibrationReport } from '@/types/intelligence';

// `satisfies` rather than an annotation: CalibrationBand is an interface, and an interface
// is not assignable to the API's `{ [key: string]: unknown }` entry type.
const validBands = [
  { band: '0.5-0.6', predicted: 0.55, actual: 0.52, count: 35 },
  { band: '0.7-0.8', predicted: 0.75, actual: 0.68, count: 42 },
] satisfies CalibrationBand[];

/** Entries a changed or broken backend could send, mixed with the two valid ones. */
const mixedBands: CalibrationReport['confidence_bands'] = [
  validBands[0],
  { band: '0.1-0.2', predicted: '0.15', actual: 0.1, count: 3 }, // number sent as a string
  { band: '0.2-0.3', predicted: 0.25, count: 4 }, // actual missing
  { predicted: 0.35, actual: 0.3, count: 5 }, // band label missing
  { band: '0.3-0.4', predicted: 0.35, actual: null, count: 5 }, // actual null
  { band: '0.8-0.9', predicted: 85, actual: 70, count: 15 }, // percent, not a 0-1 fraction
  { band: '0.9-1.0', predicted: 0.95, actual: 0.9, count: -2 }, // negative count
  { band: '0.4-0.5', predicted: 0.45, actual: 0.4, count: '7' }, // count sent as a string
  validBands[1],
];

const MALFORMED_LABELS = ['0.1-0.2', '0.2-0.3', '0.3-0.4', '0.8-0.9', '0.9-1.0', '0.4-0.5'];

function makeReport(overrides: Partial<CalibrationReport> = {}): CalibrationReport {
  return {
    category_id: null,
    sample_count: 77,
    pearson_r: 0.72,
    calibration_method: 'isotonic',
    confidence_bands: validBands,
    is_reliable: true,
    overconfidence_score: 0.04,
    last_calibrated: null,
    ...overrides,
  };
}

/** A report decoded from a JSON body, as the browser receives it (no compile-time shape). */
function decode(json: string): CalibrationReport {
  return JSON.parse(json);
}

/** Points drawn in the calibration plot (the card's header icon is an SVG with circles too). */
function plottedPoints(container: HTMLElement): number {
  const plot = container.querySelector('svg[aria-label="Calibration chart"]');
  if (!plot) throw new Error('calibration plot not rendered');
  return plot.querySelectorAll('circle').length;
}

const reportJson = (bandsJson: string) =>
  `{"category_id":null,"sample_count":77,"pearson_r":0.72,"calibration_method":"isotonic",` +
  `"confidence_bands":${bandsJson},"is_reliable":true,"overconfidence_score":0.04,"last_calibrated":null}`;

// ── parseCalibrationBands ──

describe('parseCalibrationBands', () => {
  it('keeps entries in the shape the backend sends', () => {
    expect(parseCalibrationBands(validBands)).toEqual(validBands);
  });

  it('keeps bands at the edges of the axes (0 and 1) and a zero count', () => {
    const edges = [
      { band: '0.0-0.1', predicted: 0, actual: 0, count: 0 },
      { band: '0.9-1.0', predicted: 1, actual: 1, count: 1 },
    ] satisfies CalibrationBand[];
    expect(parseCalibrationBands(edges)).toEqual(edges);
  });

  it('returns no bands when the API sends none', () => {
    expect(parseCalibrationBands(undefined)).toEqual([]);
    expect(parseCalibrationBands([])).toEqual([]);
  });

  it('leaves out entries that do not have the shape the chart plots', () => {
    expect(parseCalibrationBands(mixedBands)).toEqual(validBands);
  });

  it('copies only the four band fields', () => {
    const [band] = parseCalibrationBands([{ ...validBands[0], note: 'extra', success_rate: 0.5 }]);
    expect(band).toEqual(validBands[0]);
    expect(Object.keys(band).sort()).toEqual(['actual', 'band', 'count', 'predicted']);
  });

  it('ignores entries that are not objects', () => {
    const report = decode(reportJson(`[null, 3, "0.5-0.6", ${JSON.stringify(validBands[1])}]`));
    expect(parseCalibrationBands(report.confidence_bands)).toEqual([validBands[1]]);
  });

  it('returns no bands when confidence_bands is not a list', () => {
    const keyedByBand = decode(reportJson(`{"0.5-0.6": ${JSON.stringify(validBands[0])}}`));
    expect(parseCalibrationBands(keyedByBand.confidence_bands)).toEqual([]);

    const nullBands = decode(reportJson('null'));
    expect(parseCalibrationBands(nullBands.confidence_bands)).toEqual([]);
  });
});

// ── CalibrationChart ──

describe('CalibrationChart with bands that do not have the expected shape (BUG-109)', () => {
  it('plots and lists only the well-formed bands', () => {
    const { container } = render(<CalibrationChart reports={[makeReport({ confidence_bands: mixedBands })]} />);

    expect(plottedPoints(container)).toBe(validBands.length);
    for (const { band } of validBands) {
      expect(screen.getByText(band)).toBeTruthy();
    }
    for (const label of MALFORMED_LABELS) {
      expect(screen.queryByText(label)).toBeNull();
    }
  });

  it('never draws or prints NaN', () => {
    const { container } = render(<CalibrationChart reports={[makeReport({ confidence_bands: mixedBands })]} />);
    expect(container.innerHTML).not.toContain('NaN');
  });

  it('does not show a band with no accuracy figure as 0% accurate', () => {
    render(
      <CalibrationChart
        reports={[makeReport({ confidence_bands: [{ band: '0.3-0.4', predicted: 0.35, actual: null, count: 5 }] })]}
      />,
    );
    expect(screen.queryByText('0.3-0.4')).toBeNull();
    expect(screen.queryByText(/Bands/i)).toBeNull();
  });

  it('still shows the report when confidence_bands is not a list', () => {
    const report = decode(reportJson(`{"0.5-0.6": ${JSON.stringify(validBands[0])}}`));
    const { container } = render(<CalibrationChart reports={[report]} />);

    expect(plottedPoints(container)).toBe(0);
    expect(screen.getByText('77')).toBeTruthy();
    expect(screen.getByText('isotonic')).toBeTruthy();
  });

  it('still shows the report when the API leaves confidence_bands out', () => {
    const report = makeReport();
    Reflect.deleteProperty(report, 'confidence_bands');
    const { container } = render(<CalibrationChart reports={[report]} />);

    expect(plottedPoints(container)).toBe(0);
    expect(screen.getByText('77')).toBeTruthy();
    expect(screen.queryByText(/Bands/i)).toBeNull();
  });

  it('plots well-formed bands from the backend shape with their accuracy and count', () => {
    const { container } = render(<CalibrationChart reports={[makeReport()]} />);

    expect(plottedPoints(container)).toBe(2);
    expect(screen.getByText('Bands')).toBeTruthy();
    expect(container.textContent).toContain('52%');
    expect(container.textContent).toContain('(35)');
    expect(container.textContent).toContain('68%');
    expect(container.textContent).toContain('(42)');
  });
});
