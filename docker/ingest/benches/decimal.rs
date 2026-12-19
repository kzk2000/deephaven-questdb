//! Parsing and comparing venue decimals.
#![allow(clippy::unwrap_used, clippy::expect_used, clippy::panic)]
use criterion::{Criterion, criterion_group, criterion_main};
use ingest::decimal::Decimal;
use std::hint::black_box;

const TEXTS: [&str; 8] = [
    "45285.2",
    "0.00100000",
    "1.54571953",
    "65000.5",
    "0.00001234",
    "12345678.12345678",
    "3",
    "0.5",
];

fn benches(c: &mut Criterion) {
    c.bench_function("decimal/parse (8 texts)", |b| {
        b.iter(|| {
            for text in TEXTS {
                black_box(Decimal::parse(black_box(text)).unwrap());
            }
        })
    });
    c.bench_function("decimal/parse + to_f64 (8 texts)", |b| {
        b.iter(|| {
            for text in TEXTS {
                black_box(Decimal::parse(black_box(text)).unwrap().to_f64());
            }
        })
    });
    c.bench_function("f64 str::parse (8 texts, reference)", |b| {
        b.iter(|| {
            for text in TEXTS {
                black_box(black_box(text).parse::<f64>().unwrap());
            }
        })
    });
    let values: Vec<Decimal> = TEXTS.iter().map(|t| Decimal::parse(t).unwrap()).collect();
    c.bench_function("decimal/cmp same scale", |b| {
        let (x, y) = (
            Decimal::parse("45285.2").unwrap(),
            Decimal::parse("45285.3").unwrap(),
        );
        b.iter(|| black_box(black_box(x).cmp(&black_box(y))))
    });
    c.bench_function("decimal/cmp mixed scale", |b| {
        let (x, y) = (
            Decimal::parse("45285.2").unwrap(),
            Decimal::parse("45285.30").unwrap(),
        );
        b.iter(|| black_box(black_box(x).cmp(&black_box(y))))
    });
    c.bench_function("decimal/text (8 values)", |b| {
        let mut out = Vec::with_capacity(256);
        b.iter(|| {
            out.clear();
            for v in &values {
                v.write_ascii(&mut out);
            }
            black_box(&out);
        })
    });
}

criterion_group!(group, benches);
criterion_main!(group);
