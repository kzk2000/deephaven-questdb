//! The instruments the service ingests, interned once at start so rows carry a small id.

/// Index into the [`Instruments`] table; cheap to copy and compare.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, PartialOrd, Ord)]
pub struct InstrumentId(u32);

impl InstrumentId {
    /// Position in the [`Instruments`] table, for dense per-instrument arrays.
    pub fn index(self) -> usize {
        self.0 as usize
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ContractType {
    Spot,
    Linear,
    Inverse,
}

impl ContractType {
    /// The value stored in the `contract_type` column.
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Spot => "spot",
            Self::Linear => "linear",
            Self::Inverse => "inverse",
        }
    }
}

/// Unit of the size a venue reports.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum SizeUnit {
    Base,
    Usd,
    Contracts,
}

impl SizeUnit {
    /// The value stored in the `size_unit` column.
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Base => "BASE",
            Self::Usd => "USD",
            Self::Contracts => "CONTRACTS",
        }
    }
}

#[derive(Clone, Debug, PartialEq)]
pub struct Instrument {
    /// Stored exchange name, upper case, e.g. `COINBASE`.
    pub exchange: String,
    /// Stored symbol, e.g. `BTC-USD` or `BTC-USDC-PERP`.
    pub symbol: String,
    pub contract_type: ContractType,
    pub size_unit: SizeUnit,
    /// Native units to base coin, or to USD for inverse contracts; 1 for spot.
    pub contract_size: f64,
}

/// All instruments, built at start and read-only afterwards.
#[derive(Debug, Default)]
pub struct Instruments(Vec<Instrument>);

impl Instruments {
    pub fn add(&mut self, instrument: Instrument) -> InstrumentId {
        let id = InstrumentId(self.0.len() as u32);
        self.0.push(instrument);
        id
    }

    pub fn len(&self) -> usize {
        self.0.len()
    }

    pub fn is_empty(&self) -> bool {
        self.0.is_empty()
    }

    /// All instruments with their ids, in the order they were added.
    pub fn iter(&self) -> impl Iterator<Item = (InstrumentId, &Instrument)> {
        self.0
            .iter()
            .enumerate()
            .map(|(i, x)| (InstrumentId(i as u32), x))
    }

    /// `None` only for an id that came from another table.
    pub fn get(&self, id: InstrumentId) -> Option<&Instrument> {
        self.0.get(id.0 as usize)
    }
}
