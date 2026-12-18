# Get Spack Manifest Information

Action that validates a Spack manifest file with `yamllint` and returns information about it, mostly taken from the reserved definitions (those prefixed with `_`) in the `spack.definitions` section.

## Inputs

> [!NOTE]
> Action assumes that an appropriate repository is checked out prior to invocation

| Name | Type | Description | Required | Default | Example |
| ---- | ---- | ----------- | -------- | ------- | ------- |
| `spack-manifest-path` | `string` | The path to the spack manifest file, relative to `GITHUB_WORKSPACE` | `false` | `"spack.yaml"` | `"./some/other.spack.yaml"` |

## Outputs

| Name | Type | Description | Example |
| ---- | ---- | ----------- | ------- |
| `deployment-name` | `string` | The name of the deployment as specified in the reserved definition `_name` | `"access-om2"` |
| `deployment-version` | `string` | The version of the deployment as specified in the reserved definition `_version` | `"2025.11.000"` |
| `spack-version` | `string` | The Spack version as specified in the reserved definition `_spack-version` | `"1.0"` |
| `hpcs` | `string` | List of HPC targets for the manifest, specified in the reserved definition `_hpcs` | `"Gadi,Setonix"` |
| `access-spack-packages-version` | `string` | The ref of the `access_spack_packages` repo in the `spack.repos` section. Taken from its `commit`, `tag` or `branch` field, in that order of preference | `"2025.11.000"` |
| `builtin-spack-packages-version` | `string` | The ref of the `builtin` repo in the `spack.repos` section. Taken from its `commit`, `tag` or `branch` field, in that order of preference | `"2025.11.000"` |
| `provenance` | `string` | Comma-separated list of packages as specified in the reserved definition `_provenance` | `"access-om2,mom5,cice5"` |
| `includes` | `string` | Comma-separated list of module includes | `"access-om2,mom5,cice5,libaccessom2"` |

## Example

```yaml
# ...
jobs:
  manifest:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v6

      - id: spec
        uses: access-nri/build-cd/.github/actions/get-spack-manifest@vX  # for some version `vX`
        with:
          spack-manifest-path: spack.yaml

      - run: |
          echo "Deploying ${{ steps.spec.outputs.deployment-name }} at ${{ steps.spec.outputs.deployment-version }}"
          echo "Using Spack ${{ steps.spec.outputs.spack-version }} and access-spack-packages ${{ steps.spec.outputs.access-spack-packages-version }}"
          echo "Provenance packages: ${{ steps.spec.outputs.provenance }}"
```
