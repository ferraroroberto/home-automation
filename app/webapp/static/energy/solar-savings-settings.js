/* The Solar savings inputs sheet (#solarSavingsInputsSheet).
 *
 * The inputs of GET/PUT /api/settings/solar-savings in the shared panel
 * (widgets/savings-inputs.js); this module names the solar card's own.
 */

'use strict';

import { savingsInputs } from '../widgets/savings-inputs.js';

const EUR = { unit: 'EUR', step: '0.01' };
const STATUS = {
  type: 'choice',
  options: [['requested', 'Requested'], ['granted', 'Granted'], ['received', 'Received'], ['not_claimed', 'Not claimed']],
};
const GROUPS = [
  { title: 'Investment', fields: [
    { key: 'solar_cost_eur', label: 'Solar installation', ...EUR },
    { key: 'heat_pump_cost_eur', label: 'Heat pump', ...EUR },
    { key: 'works_tax_eur', label: 'Building-works tax', ...EUR },
    { key: 'permit_fee_eur', label: 'Permit fee', ...EUR },
  ] },
  { title: 'Income-tax deduction', fields: [
    { key: 'income_tax_status', label: 'Income-tax deduction status', ...STATUS },
    { key: 'income_tax_eur', label: 'Income-tax deduction amount', ...EUR },
  ] },
  { title: 'Property-tax (IBI) bonus', fields: [
    { key: 'property_tax_status', label: 'Property-tax bonus status', ...STATUS },
    { key: 'property_tax_eur_year', label: 'Property-tax bonus per year', unit: 'EUR/year', step: '0.01' },
    { key: 'property_tax_years', label: 'Property-tax bonus years', unit: 'years', step: '1' },
  ] },
  { title: 'Building-works tax refund', fields: [
    { key: 'works_tax_refund_status', label: 'Works-tax refund status', ...STATUS },
    { key: 'works_tax_refund_eur', label: 'Works-tax refund amount', ...EUR },
  ] },
  { title: 'Before the heat pump', fields: [
    { key: 'gas_eur_year', label: 'Gas bills', unit: 'EUR/year', step: '1' },
  ] },
];

const inputs = savingsInputs({
  prefix: 'solar',
  endpoint: '/api/settings/solar-savings',
  groups: GROUPS,
  optional: new Set(),
  placeholder: function () { return null; },
  track: 'energy.solar-savings-input',
});

// The label an input's name reads as elsewhere, such as in the savings sheet's gaps.
export const savingsInputLabel = inputs.label;

export function wireSolarSavingsSettings() {
  inputs.wire();
}
