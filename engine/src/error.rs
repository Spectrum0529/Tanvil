use pyo3::{exceptions::{PyOverflowError, PyRuntimeError, PyValueError}, PyErr};

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum EngineError {
    WideOverflow { day: usize, context: &'static str },
    InvalidInput(String),
    Runtime(String),
}

impl EngineError {
    pub(crate) fn on_day(self, day: usize) -> Self {
        match self {
            Self::WideOverflow { context, .. } => Self::WideOverflow { day, context },
            e => e,
        }
    }
}

impl From<&str> for EngineError {
    fn from(s: &str) -> Self { Self::InvalidInput(s.into()) }
}

impl From<String> for EngineError {
    fn from(s: String) -> Self { Self::InvalidInput(s) }
}

impl From<EngineError> for PyErr {
    fn from(e: EngineError) -> Self {
        match e {
            EngineError::WideOverflow { day, context } =>
                PyOverflowError::new_err(format!("overflow on day {day} in {context}")),
            EngineError::InvalidInput(s) => PyValueError::new_err(s),
            EngineError::Runtime(s) => PyRuntimeError::new_err(s),
        }
    }
}
