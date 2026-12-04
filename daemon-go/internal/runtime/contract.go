package runtime

import (
	"embed"
	"fmt"
)

//go:embed testdata/python-family-contract.json testdata/python-canonical.json
var contracts embed.FS

// ContractSmoke executes only deterministic local checks. It does not construct
// production clients or read metadata, credentials, configuration or state.
func ContractSmoke() error {
	return protocolError(func() {
		b, e := contracts.ReadFile("testdata/python-family-contract.json")
		if e != nil {
			panic(e)
		}
		f, e := decode(b)
		if e != nil {
			panic(e)
		}
		c := NewConfig(obj(f["config"]))
		require(digest(c.Raw) == f["configuration_digest"], "GO_CONTRACT_FAILED", "Python configuration canonicalization differs")
		spec := c.Spec("r0", c.S("instance_id"), "handoff-r0")
		require(equal(spec, f["spec_child"]), "GO_CONTRACT_FAILED", "Python launch lineage/token differs")
		b, e = contracts.ReadFile("testdata/python-canonical.json")
		if e != nil {
			panic(e)
		}
		f, e = decode(b)
		if e != nil {
			panic(e)
		}
		for i, v := range list(f["cases"]) {
			test := obj(v)
			require(string(canonical(test["value"])) == text(test["expected"]), "GO_CONTRACT_FAILED", fmt.Sprintf("Python canonical JSON differs in case %d", i))
		}
	})
}
