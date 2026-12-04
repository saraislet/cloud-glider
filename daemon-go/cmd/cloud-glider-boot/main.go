package main

import (
	"context"
	"flag"
	"fmt"
	glider "github.com/saraislet/cloud-glider/daemon-go/internal/runtime"
	"os"
	"time"
)

var sourceCommit = "development"

func main() {
	bootstrap := flag.Bool("bootstrap", false, "consume versioned native startup data")
	verify := flag.Bool("verify", false, "verify baked files with timing records")
	manifest := flag.Bool("write-image-manifest", false, "builder-only image manifest")
	failed := flag.Bool("failed-boot-export", false, "bounded failed startup diagnostics")
	verifierFailed := flag.Bool("verifier-failed", false, "verification caused startup failure")
	config := flag.String("config", "", "bootstrap configuration")
	expected := flag.String("expected-sha256", "", "approved archive digest")
	contextName := flag.String("context", "standalone", "verification context")
	source := flag.String("source-commit", sourceCommit, "approved source identity")
	flag.Parse()
	var err error
	switch {
	case *bootstrap:
		err = glider.NativeBootstrap(context.Background(), sourceCommit)
	case *manifest:
		err = glider.WriteImageManifest("/", *expected, *source)
	case *verify:
		err = glider.VerifyAndRecord("/", *config, *expected, *contextName, nil)
	case *failed:
		ctx, cancel := context.WithTimeout(context.Background(), 2800*time.Millisecond)
		defer cancel()
		err = glider.FailedBootExport(ctx, *config, *verifierFailed)
	default:
		flag.Usage()
		os.Exit(2)
	}
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
