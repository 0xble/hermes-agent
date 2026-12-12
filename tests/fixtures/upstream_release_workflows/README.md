# v1.0.2 upstream release workflow fixtures

Exact workflow sources from upstream commit `750c82d8c6ea29fe0d431cd71d4baef86692eb64`. They exercise the
imported release contract where the fork does not run the upstream controller.
They are test fixtures, not GitHub Actions workflows. Tests prefer the live
repository workflow if one is restored. The fork's actual CI gate and setup
composite action are checked in place.
