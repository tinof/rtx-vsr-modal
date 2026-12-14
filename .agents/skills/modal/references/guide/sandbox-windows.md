# Windows Sandboxes

<Callout variant="alpha">

Functionality and pricing are subject to change.

</Callout>

Modal Sandboxes can run Windows Server 2025. Pass a Windows Image to
`Sandbox.create()` and standard Sandbox APIs (`exec()`, `modal shell`,
[`Sandbox.filesystem`](/docs/guide/sandbox-files#filesystem-api),
[Volumes](/docs/guide/volumes),
[Cloud Bucket Mounts](/docs/guide/cloud-bucket-mounts),
[Secrets](/docs/guide/secrets),
[snapshots](/docs/guide/sandbox-snapshots),
[Tunnels](/docs/guide/sandbox-networking#forwarding-ports),
[Connect Tokens](/docs/guide/sandbox-networking#connecting-to-sandboxes-with-http-and-websockets),
and
[outbound allowlists](/docs/guide/sandbox-networking#outbound-access-control))
work out of the box.

## Getting started

Start from Modal's Windows Server 2025 [Named Image](/docs/guide/named-images)
(`modal/base/windows-server:latest`, or a date-pinned tag like
`modal/base/windows-server:2026-12-03` for reproducible builds):

<CodeTabs>
  {#snippet python()}

```python notest
import modal

app = modal.App.lookup("windows-sandbox", create_if_missing=True)
image = modal.Image.from_name("modal/base/windows-server:latest")

sb = modal.Sandbox.create(app=app, image=image, memory=8192)
try:
    p = sb.exec("cmd", "/c", "ver && whoami")
    print(p.stdout.read())
finally:
    sb.terminate()
```

{/snippet}

{#snippet javascript()}

```javascript notest
import { ModalClient } from "modal";

const modal = new ModalClient();
const app = await modal.apps.fromName("windows-sandbox", {
  createIfMissing: true,
});
const image = await modal.images.fromName("modal/base/windows-server:latest");

const sb = await modal.sandboxes.create(app, image, {
  memoryMiB: 8192,
});
try {
  const p = await sb.exec(["cmd", "/c", "ver && whoami"]);
  console.log(await p.stdout.readText());
} finally {
  await sb.terminate();
}
```

{/snippet}

{#snippet go()}

```go notest
package main

import (
	"context"
	"fmt"
	"io"

	modal "github.com/modal-labs/modal-client/go"
)

func main() {
	ctx := context.Background()
	mc, err := modal.NewClient()
	if err != nil {
		panic(err)
	}

	app, err := mc.Apps.FromName(ctx, "windows-sandbox", &modal.AppFromNameParams{
		CreateIfMissing: true,
	})
	if err != nil {
		panic(err)
	}
	image, err := mc.Images.FromName(ctx, "modal/base/windows-server:latest", nil)
	if err != nil {
		panic(err)
	}

	sb, err := mc.Sandboxes.Create(ctx, app, image, &modal.SandboxCreateParams{
		MemoryMiB: 8192,
	})
	if err != nil {
		panic(err)
	}
	defer sb.Terminate(ctx, nil)

	p, err := sb.Exec(ctx, []string{"cmd", "/c", "ver && whoami"}, nil)
	if err != nil {
		panic(err)
	}
	stdout, err := io.ReadAll(p.Stdout)
	if err != nil {
		panic(err)
	}
	fmt.Println(string(stdout))
}
```

{/snippet} </CodeTabs>

## Customizing the Image

Customize the base Image by booting a Sandbox, installing packages via `exec()`,
and saving a
[Filesystem Snapshot](/docs/guide/sandbox-snapshots#filesystem-snapshots) as a
[Named Image](/docs/guide/named-images).

Filesystem Snapshots expire after 30 days by default. Disable expiry when
building a long-lived Image (see
[Snapshot Retention](/docs/guide/sandbox-snapshots#snapshot-retention)):

<CodeTabs>
  {#snippet python()}

```python notest
import modal

app = modal.App.lookup("windows-image-build", create_if_missing=True)
base = modal.Image.from_name("modal/base/windows-server:2026-12-03")

sb = modal.Sandbox.create(app=app, image=base, memory=8192)
try:
    p = sb.exec(
        "powershell",
        "-NoProfile",
        "-Command",
        "$ErrorActionPreference = 'Stop'; "
        "Invoke-WebRequest -UseBasicParsing https://example.com/app.msi -OutFile C:\\app.msi; "
        "$p = Start-Process msiexec.exe -Wait -PassThru -ArgumentList '/i C:\\app.msi /qn /norestart'; "
        "if ($p.ExitCode -ne 0) { exit $p.ExitCode }",
    )
    if (code := p.wait()) != 0:
        raise RuntimeError(f"installer failed with exit code {code}")
    sb.snapshot_filesystem(ttl=None).publish("my-windows-env:v1")
finally:
    sb.terminate()

# Launch later from your published Image
sb2 = modal.Sandbox.create(
    app=app,
    image=modal.Image.from_name("my-windows-env:v1"),
    memory=8192,
)
try:
    ...
finally:
    sb2.terminate()
```

{/snippet}

{#snippet javascript()}

```javascript notest
import { ModalClient } from "modal";

const modal = new ModalClient();
const app = await modal.apps.fromName("windows-image-build", {
  createIfMissing: true,
});
const base = await modal.images.fromName(
  "modal/base/windows-server:2026-12-03",
);

const sb = await modal.sandboxes.create(app, base, {
  memoryMiB: 8192,
});
try {
  const p = await sb.exec([
    "powershell",
    "-NoProfile",
    "-Command",
    "$ErrorActionPreference = 'Stop'; " +
      "Invoke-WebRequest -UseBasicParsing https://example.com/app.msi -OutFile C:\\app.msi; " +
      "$p = Start-Process msiexec.exe -Wait -PassThru -ArgumentList '/i C:\\app.msi /qn /norestart'; " +
      "if ($p.ExitCode -ne 0) { exit $p.ExitCode }",
  ]);
  const code = await p.wait();
  if (code !== 0) {
    throw new Error(`installer failed with exit code ${code}`);
  }
  const custom = await sb.snapshotFilesystem({ ttlMs: null });
  await custom.publish("my-windows-env:v1");
} finally {
  await sb.terminate();
}

// Launch later from your published Image
const customImage = await modal.images.fromName("my-windows-env:v1");
const sb2 = await modal.sandboxes.create(app, customImage, {
  memoryMiB: 8192,
});
try {
  // ...
} finally {
  await sb2.terminate();
}
```

{/snippet}

{#snippet go()}

```go notest
package main

import (
	"context"
	"fmt"

	modal "github.com/modal-labs/modal-client/go"
)

func main() {
	ctx := context.Background()
	mc, err := modal.NewClient()
	if err != nil {
		panic(err)
	}

	app, err := mc.Apps.FromName(ctx, "windows-image-build", &modal.AppFromNameParams{
		CreateIfMissing: true,
	})
	if err != nil {
		panic(err)
	}
	base, err := mc.Images.FromName(ctx, "modal/base/windows-server:2026-12-03", nil)
	if err != nil {
		panic(err)
	}

	sb, err := mc.Sandboxes.Create(ctx, app, base, &modal.SandboxCreateParams{
		MemoryMiB: 8192,
	})
	if err != nil {
		panic(err)
	}
	defer sb.Terminate(ctx, nil)

	p, err := sb.Exec(ctx, []string{
		"powershell",
		"-NoProfile",
		"-Command",
		`$ErrorActionPreference = 'Stop'; Invoke-WebRequest -UseBasicParsing https://example.com/app.msi -OutFile C:\app.msi; $p = Start-Process msiexec.exe -Wait -PassThru -ArgumentList '/i C:\app.msi /qn /norestart'; if ($p.ExitCode -ne 0) { exit $p.ExitCode }`,
	}, nil)
	if err != nil {
		panic(err)
	}
	exitCode, err := p.Wait(ctx, nil)
	if err != nil || exitCode != 0 {
		panic(fmt.Sprintf("installer failed (code=%d, err=%v)", exitCode, err))
	}

	custom, err := sb.SnapshotFilesystem(ctx, &modal.SandboxSnapshotFilesystemParams{
		TTL: modal.NoExpiryTTL,
	})
	if err != nil {
		panic(err)
	}
	if err := custom.Publish(ctx, "my-windows-env:v1", nil); err != nil {
		panic(err)
	}

	// Launch later from your published Image
	customImage, err := mc.Images.FromName(ctx, "my-windows-env:v1", nil)
	if err != nil {
		panic(err)
	}
	sb2, err := mc.Sandboxes.Create(ctx, app, customImage, &modal.SandboxCreateParams{
		MemoryMiB: 8192,
	})
	if err != nil {
		panic(err)
	}
	defer sb2.Terminate(ctx, nil)
}
```

{/snippet} </CodeTabs>

## Desktop and computer use

Windows Sandboxes include a `1920x1080` desktop display, so GUI apps,
screenshots (`Pillow`, `mss`, `pyautogui`), and mouse/keyboard input
(`pyautogui`, `pywinauto`, Windows UI Automation) work directly from `exec()`.

### Fast rollouts with Memory Snapshots

For fast startup in evals or computer-use loops, take a
[Memory Snapshot](/docs/guide/sandbox-snapshots#memory-snapshots) of a booted
Sandbox and restore from it.

Wait for all `exec()` calls to finish before taking a Memory Snapshot, and start
any GUI app or background service you want open in the snapshot from the Sandbox
entrypoint or a Windows scheduled task (processes started by `exec()` stop when
that `exec()` exits; see
[Memory Snapshot limitations](/docs/guide/sandbox-snapshots#limitations)).

### Viewing the desktop live

Install a VNC server (such as TightVNC + noVNC) and expose it over
`encrypted_ports` with
[Connect Tokens](/docs/guide/sandbox-networking#connecting-to-sandboxes-with-http-and-websockets)
for authenticated browser access, or over `unencrypted_ports` for raw VNC
(`5900`). See
[Watch a computer-use agent work in real-time over VNC](/docs/examples/computer_use_vnc)
for the general VNC-over-tunnel pattern on Modal.

## Resources and pricing

* **CPU:** `0.125` vCPUs minimum and default; CPU bursting works the same as on
  Linux Sandboxes.
* **Memory:** `2048` MiB minimum and default. Memory bursting is not supported
  yet, so size `memory` for peak usage.
* **Disk:** `512` GiB.

Windows Sandbox pricing:

| Resource   | Per second               | Per hour              |
| ---------- | ------------------------ | --------------------- |
| **CPU**    | `$0.00005913` / vCPU / s | `$0.2129` / vCPU / hr |
| **Memory** | `$0.00000667` / GiB / s  | `$0.0240` / GiB / hr  |

See [Sandbox pricing and resources](/docs/guide/sandbox-resources) for general
billing details.

## Limitations

* **Directory Snapshots:** `snapshot_directory()` and `mount_image()` are not
  supported.
* **Sidecars:** [Sandbox Sidecars](/docs/guide/sandbox-sidecars) run Linux
  Images only, and their
  [memory reserve](/docs/guide/sandbox-sidecars#resource-configuration) must
  leave the Windows Sandbox at least `2048` MiB.
* **Secret injection and HTTPS inspection:**
  [Secret injection](/docs/guide/outbound-policies#secret-injection) and
  HTTPS-decrypting [Outbound Policies](/docs/guide/outbound-policies) are not
  supported. IP/CIDR and domain allowlists work.
* **`block_network=True`:** Use
  `outbound_policy=modal.OutboundPolicy(routes=[modal.OutboundRoute.any().block()])`
  to block outbound traffic instead.
* **Drive-letter paths in SDKs:** Pass `/...` paths (rooted on `C:\`, e.g.
  `/Users/Administrator/app`) to `workdir`, `volumes`, `cloud_bucket_mounts`,
  and `Sandbox.filesystem` instead of `C:\...`.
* **GPUs and ARM64:** Windows Sandboxes run on `x86_64` CPUs only.
* **Sandboxes only:** Modal Functions, Classes, and Endpoints are not supported.
