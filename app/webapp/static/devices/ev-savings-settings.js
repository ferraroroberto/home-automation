/* The car's Savings inputs sheet (#evSavingsInputsSheet), opened from the Car card.
 *
 * The inputs of GET/PUT /api/settings/ev-savings in the shared panel
 * (widgets/savings-inputs.js); this module names the car's own.
 */

'use strict';

import { trimNum } from '../shared/format.js';
import { savingsInputs } from '../widgets/savings-inputs.js';

const YEARLY = { unit: 'EUR/year', step: '1' };
const GROUPS = [
  { title: 'Purchase', fields: [
    { key: 'purchase_date', label: 'Purchase date', type: 'date' },
    { key: 'purchase_odometer_km', label: 'Odometer that day', unit: 'km', step: '1' },
  ] },
  { title: 'Electric car', fields: [
    { key: 'ev_price_eur', label: 'Purchase price', unit: 'EUR', step: '1' },
    { key: 'incentives_eur', label: 'Tax incentives', unit: 'EUR', step: '1' },
    { key: 'charger_eur', label: 'Home charger', unit: 'EUR', step: '1' },
    { key: 'ev_kwh_per_100km', label: 'Efficiency', unit: 'kWh/100 km', step: '0.1' },
    { key: 'ev_insurance_eur_year', label: 'Insurance', ...YEARLY },
    { key: 'ev_maintenance_eur_year', label: 'Maintenance', ...YEARLY },
    { key: 'ev_road_tax_eur_year', label: 'Road tax', ...YEARLY },
  ] },
  { title: 'Previous car', fields: [
    { key: 'old_price_eur', label: 'Purchase price', unit: 'EUR', step: '1' },
    { key: 'old_value_eur', label: 'Sale price', unit: 'EUR', step: '1' },
    { key: 'old_repair_eur', label: 'Repair needed to keep it', unit: 'EUR', step: '1' },
    { key: 'old_l_per_100km', label: 'Fuel consumption', unit: 'L/100 km', step: '0.1' },
    { key: 'old_fuel_eur_l', label: 'Fuel price', unit: 'EUR/L', step: '0.001' },
    { key: 'old_insurance_eur_year', label: 'Insurance', ...YEARLY },
    { key: 'old_maintenance_eur_year', label: 'Maintenance', ...YEARLY },
    { key: 'old_road_tax_eur_year', label: 'Road tax', ...YEARLY },
  ] },
  { title: 'Charging away and estimates', fields: [
    { key: 'other_eur_kwh', label: 'Other chargers', unit: 'EUR/kWh', step: '0.001' },
    { key: 'estimated_eur_kwh', label: 'Price of estimated charges', unit: 'EUR/kWh', step: '0.001' },
    { key: 'before_recording_eur_kwh', label: 'Charging before recording', unit: 'EUR/kWh', step: '0.001' },
  ] },
];
// These have a default when empty, or are in no total: empty is not a gap.
const OPTIONAL = new Set([
  'ev_kwh_per_100km', 'old_price_eur', 'estimated_eur_kwh', 'other_eur_kwh', 'before_recording_eur_kwh',
]);

const inputs = savingsInputs({
  prefix: 'ev',
  endpoint: '/api/settings/ev-savings',
  groups: GROUPS,
  optional: OPTIONAL,
  placeholder: function (field, current) {
    const measured = current.measured_kwh_per_100km;
    if (field.key === 'ev_kwh_per_100km' && measured != null) return '~' + trimNum(measured);
    return field.key === 'estimated_eur_kwh' ? 'Average' : null;
  },
  keyPrefixes: { ev_: 'electric car ', old_: 'previous car ' },
  keyNames: { tariff: 'electricity tariff' },
  track: 'devices.ev-savings-input',
});

// The label an input's name reads as elsewhere, such as in the savings sheet's gaps.
export const savingsInputLabel = inputs.label;

// `(trigger, onClose)` that opens the sheet on that input; null for a gap with no input here.
export function savingsInputOpener(key) {
  if (!inputs.has(key)) return null;
  return function (trigger, onClose) { inputs.openAt(key, trigger, onClose); };
}

export function wireEvSavingsSettings() {
  inputs.wire();
}
