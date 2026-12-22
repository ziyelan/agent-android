BINARY := phone-remote
LDFLAGS := -s -w

.PHONY: build-arm64 build-amd64 test clean

build-arm64:
	CGO_ENABLED=0 GOOS=linux GOARCH=arm64 go build -trimpath -ldflags "$(LDFLAGS)" -o $(BINARY) .

build-amd64:
	CGO_ENABLED=0 GOOS=linux GOARCH=amd64 go build -trimpath -ldflags "$(LDFLAGS)" -o $(BINARY)-amd64 .

test:
	go vet ./...
	go test ./...

clean:
	rm -f $(BINARY) $(BINARY)-amd64 $(BINARY).exe
