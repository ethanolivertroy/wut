BLOOD ?= blood
export BLOOD_CPU ?= generic
.PHONY: all build test install rust

all: build

build:
	cd blood && $(BLOOD) build

test: build
	cd blood && $(BLOOD) check && $(BLOOD) test --release
	WUT_BIN="$(CURDIR)/blood/wut" python3 -m unittest discover -s tests

install:
	BLOOD="$(BLOOD)" sh ./install.sh

rust:
	cargo build --locked --release
