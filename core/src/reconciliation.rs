use std::collections::HashMap;
use std::str::FromStr;
use pyo3::prelude::*;
use rust_decimal::Decimal;
use rust_decimal::prelude::ToPrimitive;
use crate::portfolio::{PortfolioEngine, PositionSide};
use crate::types::Money;

// ─── ReconciliationDriftSeverity ────────────────────────────────────────────────

#[pyclass(eq, eq_int, from_py_object)]
#[derive(Clone, Debug, PartialEq)]
pub enum ReconciliationDriftSeverity {
    InSync,
    Warning,
    Critical,
}

// ─── PositionDrift ──────────────────────────────────────────────────────────────

#[pyclass(from_py_object)]
#[derive(Clone, Debug)]
pub struct PositionDrift {
    #[pyo3(get)]
    pub instrument_id: String,
    #[pyo3(get)]
    pub expected_side: String,
    #[pyo3(get)]
    pub expected_quantity: i64,
    #[pyo3(get)]
    pub actual_side: String,
    #[pyo3(get)]
    pub actual_quantity: i64,
    #[pyo3(get)]
    pub quantity_drift: i64,
    #[pyo3(get)]
    pub expected_quantity_str: String,
    #[pyo3(get)]
    pub actual_quantity_str: String,
    #[pyo3(get)]
    pub quantity_drift_str: String,
    pub(crate) drift_fraction_val: f64,
}

// ─── ReconciliationResult ────────────────────────────────────────────────────────

#[pyclass(from_py_object)]
#[derive(Clone, Debug)]
pub struct ReconciliationResult {
    #[pyo3(get)]
    pub severity: ReconciliationDriftSeverity,
    #[pyo3(get)]
    pub position_drifts: Vec<PositionDrift>,
    #[pyo3(get)]
    pub cash_expected: Money,
    #[pyo3(get)]
    pub cash_actual: Money,
    #[pyo3(get)]
    pub cash_drift: Money,
    #[pyo3(get)]
    pub summary: String,
}

// ─── ReconciliationConfig ────────────────────────────────────────────────────────

#[pyclass(from_py_object)]
#[derive(Clone, Debug)]
pub struct ReconciliationConfig {
    #[pyo3(get, set)]
    pub critical_drift_fraction: f64,
    #[pyo3(get, set)]
    pub warning_drift_fraction: f64,
}

#[pymethods]
impl ReconciliationConfig {
    #[new]
    #[pyo3(signature = (critical_drift_fraction=None, warning_drift_fraction=None))]
    pub fn new(critical_drift_fraction: Option<f64>, warning_drift_fraction: Option<f64>) -> Self {
        Self {
            critical_drift_fraction: critical_drift_fraction.unwrap_or(0.05),
            warning_drift_fraction: warning_drift_fraction.unwrap_or(0.01),
        }
    }
}

impl Default for ReconciliationConfig {
    fn default() -> Self {
        Self {
            critical_drift_fraction: 0.05,
            warning_drift_fraction: 0.01,
        }
    }
}

// ─── BrokerPosition ────────────────────────────────────────────────────────────

#[pyclass(from_py_object)]
#[derive(Clone, Debug)]
pub struct BrokerPosition {
    #[pyo3(get)]
    pub instrument_id: String,
    #[pyo3(get)]
    pub side: String,
    #[pyo3(get)]
    pub quantity: i64,
    pub(crate) exact_quantity_dec: Decimal,
}

#[pymethods]
impl BrokerPosition {
    #[new]
    #[pyo3(signature = (instrument_id, side, quantity, exact_quantity=None))]
    pub fn new(
        instrument_id: String,
        side: String,
        quantity: i64,
        exact_quantity: Option<&str>,
    ) -> PyResult<Self> {
        let exact_quantity_dec = match exact_quantity {
            Some(raw) => Decimal::from_str(raw.trim()).map_err(|e| {
                pyo3::exceptions::PyValueError::new_err(format!(
                    "Invalid exact_quantity '{}': {}",
                    raw, e
                ))
            })?,
            None => Decimal::from(quantity),
        };
        Ok(Self {
            instrument_id,
            side,
            quantity,
            exact_quantity_dec,
        })
    }

    #[staticmethod]
    pub fn fractional(instrument_id: String, side: String, quantity: &str) -> PyResult<Self> {
        let dec = Decimal::from_str(quantity.trim()).map_err(|e| {
            pyo3::exceptions::PyValueError::new_err(format!("Invalid quantity '{}': {}", quantity, e))
        })?;
        Ok(Self {
            instrument_id,
            side,
            quantity: dec.floor().to_i64().unwrap_or(0),
            exact_quantity_dec: dec,
        })
    }

    #[getter]
    pub fn exact_quantity(&self) -> String {
        self.exact_quantity_dec.to_string()
    }
}

// ─── ReconciliationEngine ────────────────────────────────────────────────────────

#[pyclass(from_py_object)]
#[derive(Clone, Debug)]
pub struct ReconciliationEngine {
    config: ReconciliationConfig,
}

#[pymethods]
impl ReconciliationEngine {
    #[new]
    #[pyo3(signature = (config=None))]
    pub fn new(config: Option<ReconciliationConfig>) -> Self {
        Self {
            config: config.unwrap_or_default(),
        }
    }

    pub fn compare(
        &self,
        portfolio: &PortfolioEngine,
        broker_positions: Vec<BrokerPosition>,
        broker_cash: &Money,
    ) -> ReconciliationResult {
        let broker_map: HashMap<&str, &BrokerPosition> = broker_positions
            .iter()
            .map(|bp| (bp.instrument_id.as_str(), bp))
            .collect();

        let mut position_drifts: Vec<PositionDrift> = Vec::new();

        for (inst_id, pos) in &portfolio.positions {
            let broker_pos = broker_map.get(inst_id.as_str());
            let (expected_side, expected_dec) =
                signed_position_dec(pos.side, pos.exact_quantity_dec);
            let (actual_side, actual_dec) = match broker_pos {
                Some(bp) => (bp.side.clone(), signed_broker_dec(&bp.side, bp.exact_quantity_dec)),
                None => ("FLAT".to_string(), Decimal::ZERO),
            };
            position_drifts.push(build_position_drift(
                inst_id.clone(),
                expected_side,
                expected_dec,
                actual_side,
                actual_dec,
            ));
        }

        for bp in &broker_positions {
            if !portfolio.positions.contains_key(&bp.instrument_id) {
                let actual_dec = signed_broker_dec(&bp.side, bp.exact_quantity_dec);
                position_drifts.push(build_position_drift(
                    bp.instrument_id.clone(),
                    "FLAT".to_string(),
                    Decimal::ZERO,
                    bp.side.clone(),
                    actual_dec,
                ));
            }
        }

        let cash_expected = portfolio.get_cash_balance();
        let cash_actual = broker_cash.clone();
        let cash_drift_amount = (cash_expected.amount - cash_actual.amount).abs();

        // Determine severity
        let severity = self.compute_severity(&position_drifts, cash_expected.amount, cash_actual.amount);

        let summary = format!(
            "Reconciliation: {:?} — {} position drift(s), cash drift {}",
            severity,
            position_drifts.len(),
            cash_drift_amount,
        );

        let cash_drift = Money { amount: cash_drift_amount, currency: cash_expected.currency.clone() };

        ReconciliationResult {
            severity,
            position_drifts,
            cash_expected,
            cash_actual,
            cash_drift,
            summary,
        }
    }
}

impl ReconciliationEngine {
    fn compute_severity(
        &self,
        drifts: &[PositionDrift],
        cash_exp_amount: Decimal,
        cash_act_amount: Decimal,
    ) -> ReconciliationDriftSeverity {
        let mut severity = ReconciliationDriftSeverity::InSync;

        for pd in drifts {
            let drift_fraction = pd.drift_fraction_val;

            if drift_fraction > self.config.critical_drift_fraction {
                return ReconciliationDriftSeverity::Critical;
            }
            if drift_fraction > self.config.warning_drift_fraction {
                severity = ReconciliationDriftSeverity::Warning;
            }
        }

        // Cash drift check
        if severity != ReconciliationDriftSeverity::Critical {
            let cash_drift_amount = (cash_exp_amount - cash_act_amount).abs();
            let max_cash = cash_exp_amount
                .abs()
                .max(cash_act_amount.abs())
                .max(Decimal::ONE);
            let cash_drift_fraction = cash_drift_amount.to_f64().unwrap_or(0.0) / max_cash.to_f64().unwrap_or(1.0);

            if cash_drift_fraction > self.config.critical_drift_fraction {
                return ReconciliationDriftSeverity::Critical;
            }
            if cash_drift_fraction > self.config.warning_drift_fraction {
                severity = ReconciliationDriftSeverity::Warning;
            }
        }

        severity
    }
}

// ─── Private helpers ─────────────────────────────────────────────────────────────

fn signed_broker_dec(side: &str, quantity: Decimal) -> Decimal {
    match side.to_ascii_uppercase().as_str() {
        "LONG" | "BUY" => quantity,
        "SHORT" | "SELL" => -quantity.abs(),
        _ => Decimal::ZERO,
    }
}

fn signed_position_dec(side: PositionSide, quantity: Decimal) -> (String, Decimal) {
    match side {
        PositionSide::Flat => ("FLAT".to_string(), Decimal::ZERO),
        PositionSide::Long => ("LONG".to_string(), quantity),
        PositionSide::Short => ("SHORT".to_string(), -quantity),
    }
}

fn build_position_drift(
    instrument_id: String,
    expected_side: String,
    expected_dec: Decimal,
    actual_side: String,
    actual_dec: Decimal,
) -> PositionDrift {
    let drift_dec = (expected_dec - actual_dec).abs();
    let max_dec = expected_dec.abs().max(actual_dec.abs());
    let drift_fraction_val = if max_dec > Decimal::ZERO {
        (drift_dec / max_dec).to_f64().unwrap_or(0.0)
    } else {
        0.0
    };
    let quantity_drift = if drift_dec > Decimal::ZERO {
        drift_dec.ceil().to_i64().unwrap_or(1).max(1)
    } else {
        0
    };
    PositionDrift {
        instrument_id,
        expected_side,
        expected_quantity: expected_dec.to_i64().unwrap_or(0),
        actual_side,
        actual_quantity: actual_dec.to_i64().unwrap_or(0),
        quantity_drift,
        expected_quantity_str: expected_dec.to_string(),
        actual_quantity_str: actual_dec.to_string(),
        quantity_drift_str: drift_dec.to_string(),
        drift_fraction_val,
    }
}

// ─── Tests ───────────────────────────────────────────────────────────────────────

#[cfg(test)]
mod tests {
    use super::*;
    use crate::portfolio::PortfolioEngine;

    fn engine() -> PortfolioEngine {
        PortfolioEngine::new("USD", &Money::new("100000", "USD"))
    }

    fn apply(engine: &mut PortfolioEngine, instrument: &str, side: &str, qty: u64, price: i64) {
        engine
            .apply_fill(instrument, side, qty, &Money::new(&price.to_string(), "USD"), None)
            .unwrap();
    }

    fn broker_pos(instrument: &str, side: &str, qty: i64) -> BrokerPosition {
        BrokerPosition::new(instrument.to_string(), side.to_string(), qty, None).unwrap()
    }

    #[test]
    fn test_in_sync() {
        let mut p = engine();
        apply(&mut p, "AAPL", "buy", 100, 50);
        let re = ReconciliationEngine::new(None);
        let result = re.compare(
            &p,
            vec![broker_pos("AAPL", "LONG", 100)],
            &Money::new("95000", "USD"),
        );
        assert_eq!(result.severity, ReconciliationDriftSeverity::InSync);
        assert_eq!(result.position_drifts.len(), 1);
        assert_eq!(result.position_drifts[0].quantity_drift, 0);
    }

    #[test]
    fn test_small_position_drift_warning() {
        let mut p = engine();
        apply(&mut p, "AAPL", "buy", 100, 50);
        let re = ReconciliationEngine::new(None);
        let result = re.compare(
            &p,
            vec![broker_pos("AAPL", "LONG", 98)],
            &Money::new("95000", "USD"),
        );
        assert_eq!(result.severity, ReconciliationDriftSeverity::Warning);
    }

    #[test]
    fn test_large_position_drift_critical() {
        let mut p = engine();
        apply(&mut p, "AAPL", "buy", 100, 50);
        let re = ReconciliationEngine::new(None);
        let result = re.compare(
            &p,
            vec![broker_pos("AAPL", "LONG", 80)],
            &Money::new("95000", "USD"),
        );
        assert_eq!(result.severity, ReconciliationDriftSeverity::Critical);
    }

    #[test]
    fn test_cash_drift_critical() {
        let mut p = engine();
        apply(&mut p, "AAPL", "buy", 100, 50);
        let re = ReconciliationEngine::new(None);
        let result = re.compare(
            &p,
            vec![broker_pos("AAPL", "LONG", 100)],
            &Money::new("90000", "USD"),
        );
        assert_eq!(result.severity, ReconciliationDriftSeverity::Critical);
    }

    #[test]
    fn test_broker_has_unknown_position() {
        let mut p = engine();
        apply(&mut p, "AAPL", "buy", 100, 50);
        let re = ReconciliationEngine::new(None);
        let result = re.compare(
            &p,
            vec![
                broker_pos("AAPL", "LONG", 100),
                broker_pos("GOOG", "SHORT", 50),
            ],
            &Money::new("95000", "USD"),
        );
        assert_eq!(result.severity, ReconciliationDriftSeverity::Critical);
        assert_eq!(result.position_drifts.len(), 2);
    }

    #[test]
    fn test_portfolio_has_unknown_position() {
        let mut p = engine();
        apply(&mut p, "AAPL", "buy", 100, 50);
        apply(&mut p, "MSFT", "sell", 50, 200);
        let re = ReconciliationEngine::new(None);
        let result = re.compare(
            &p,
            vec![broker_pos("AAPL", "LONG", 100)],
            &Money::new("105000", "USD"),
        );
        assert_eq!(result.severity, ReconciliationDriftSeverity::Critical);
        assert_eq!(result.position_drifts.len(), 2);
    }

    #[test]
    fn test_empty_portfolio() {
        let p = engine();
        let re = ReconciliationEngine::new(None);
        let result = re.compare(&p, vec![], &Money::new("100000", "USD"));
        assert_eq!(result.severity, ReconciliationDriftSeverity::InSync);
        assert_eq!(result.position_drifts.len(), 0);
    }

    #[test]
    fn test_multiple_drifts_collected() {
        let mut p = engine();
        apply(&mut p, "AAPL", "buy", 100, 50);
        apply(&mut p, "MSFT", "sell", 50, 200);
        apply(&mut p, "SPY", "buy", 200, 400);
        let re = ReconciliationEngine::new(None);
        let result = re.compare(
            &p,
            vec![
                broker_pos("AAPL", "LONG", 100),
                broker_pos("MSFT", "SHORT", 48),
                broker_pos("SPY", "LONG", 200),
            ],
            &Money::new("25000", "USD"),
        );
        assert_eq!(result.severity, ReconciliationDriftSeverity::Warning);
        assert_eq!(result.position_drifts.len(), 3);
    }

    #[test]
    fn test_fractional_crypto_reconciliation_detects_drift() {
        let mut p = engine();
        p.apply_decimal_fill(
            "BTC/USD",
            "buy",
            &crate::types::Quantity::new("0.025"),
            &Money::new("60000", "USD"),
            None,
        ).unwrap();
        let re = ReconciliationEngine::new(None);
        let synced = re.compare(
            &p,
            vec![BrokerPosition::fractional("BTC/USD".to_string(), "LONG".to_string(), "0.025").unwrap()],
            &Money::new("98500", "USD"),
        );
        assert_eq!(synced.severity, ReconciliationDriftSeverity::InSync);

        let drifted = re.compare(
            &p,
            vec![BrokerPosition::fractional("BTC/USD".to_string(), "LONG".to_string(), "0.020").unwrap()],
            &Money::new("98500", "USD"),
        );
        assert_eq!(drifted.severity, ReconciliationDriftSeverity::Critical);
        assert!(drifted.position_drifts[0].quantity_drift > 0);
        assert_eq!(drifted.position_drifts[0].quantity_drift_str, "0.005");
    }
}
