/* The Seasonal ceiling card's year chart (Chart.js, loaded by energy.js).
 *
 * Built on charts.js's shared palette, scales and options so it themes like
 * the other Energy charts; kept apart because charts.js sits near the
 * file-size limit.
 */

'use strict';

import { baseScales, commonOptions, envelope, palette } from './charts.js';

// ------------------------------------------------------ seasonal ceiling
// The year in kWh/day: the clear-sky ceiling as a dashed --attention line over
// the measured days as --on bars, with today marked in --accent. Each day's
// share of its own ceiling rides in the tooltip. Days an outlier rule left out
// are not drawn; the card's note counts them.
const CEILING_DAY = { day: 'numeric', month: 'short' };

function ceilingDayLabel(iso) {
  return new Date(iso + 'T12:00').toLocaleDateString('en-GB', CEILING_DAY);
}

// A vertical rule at the chart's ``$todayIndex``.
const ceilingTodayMarker = {
  id: 'ceilingToday',
  afterDatasetsDraw: function (chart) {
    const index = chart.$todayIndex;
    if (index == null || index < 0) return;
    const color = palette().accent;
    const x = chart.scales.x.getPixelForValue(index);
    const area = chart.chartArea;
    const ctx = chart.ctx;
    ctx.save();
    ctx.strokeStyle = color;
    ctx.lineWidth = 1.5;
    ctx.beginPath();
    ctx.moveTo(x, area.top);
    ctx.lineTo(x, area.bottom);
    ctx.stroke();
    ctx.fillStyle = color;
    ctx.font = '600 11px system-ui, sans-serif';
    ctx.textAlign = 'right';
    ctx.fillText('Today', x - 4, area.top + 10);
    ctx.restore();
  },
};

function ceilingColors(chart, pal) {
  chart.data.datasets[0].borderColor = pal.attention;
  chart.data.datasets[0].backgroundColor = pal.attention;
  chart.data.datasets[1].borderColor = pal.gen;
  chart.data.datasets[1].backgroundColor = pal.gen;
}

function ceilingScales(pal, chart) {
  const scales = baseScales(pal, 'kWh/day');
  scales.x.ticks.autoSkip = false;
  scales.x.ticks.maxTicksLimit = undefined;
  // One narrow month letter on the first of each month, nothing elsewhere.
  scales.x.ticks.callback = function (_value, index) {
    const label = chart ? chart.data.labels[index] : null;
    return label && label.endsWith('-01')
      ? new Date(label + 'T12:00').toLocaleDateString('en-GB', { month: 'narrow' })
      : '';
  };
  return scales;
}

export function createCeilingChart(canvas) {
  const pal = palette();
  const ceiling = envelope('Clear-sky ceiling', pal.attention);
  ceiling.type = 'line';
  ceiling.borderDash = [5, 4];
  ceiling.order = 0;
  const measured = {
    type: 'bar',
    label: 'Measured',
    data: [],
    backgroundColor: pal.gen,
    borderColor: pal.gen,
    barPercentage: 1,
    categoryPercentage: 1,
    order: 1,
  };
  const options = commonOptions(pal, 'kWh/day', true);
  options.elements.line.tension = 0;
  options.plugins.tooltip = {
    // A left-out or future day has no measured line to show.
    filter: function (item) {
      if (item.datasetIndex === 0) return true;
      const day = (item.chart.$ceilingDays || [])[item.dataIndex] || {};
      return day.share != null;
    },
    callbacks: {
      title: function (items) {
        return items.length ? ceilingDayLabel(items[0].label) : '';
      },
      label: function (item) {
        const day = (item.chart.$ceilingDays || [])[item.dataIndex] || {};
        if (item.datasetIndex === 0) return 'Ceiling ' + Number(item.parsed.y).toFixed(1) + ' kWh';
        return 'Measured ' + Number(day.measured_kwh).toFixed(1) + ' kWh · '
          + Math.round(day.share * 100) + '% of the ceiling';
      },
    },
  };
  const chart = new Chart(canvas.getContext('2d'), {
    type: 'bar',
    data: { labels: [], datasets: [ceiling, measured] },
    options: options,
    plugins: [ceilingTodayMarker],
  });
  chart.options.scales = ceilingScales(pal, chart);
  chart.update('none');
  return chart;
}

export function setCeilingData(chart, days, todayIso) {
  chart.$ceilingDays = days;
  chart.$todayIndex = days.findIndex(function (d) { return d.date === todayIso; });
  chart.data.labels = days.map(function (d) { return d.date; });
  chart.data.datasets[0].data = days.map(function (d) { return d.ceiling_kwh; });
  chart.data.datasets[1].data = days.map(function (d) {
    return d.share == null ? null : d.measured_kwh;
  });
  chart.update('none');
}

export function restyleCeiling(chart) {
  if (!chart) return;
  const pal = palette();
  chart.options.plugins.legend.labels.color = pal.ink;
  ceilingColors(chart, pal);
  chart.options.scales = ceilingScales(pal, chart);
  chart.update('none');
}
