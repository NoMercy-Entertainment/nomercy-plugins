# NoMercy Plugins

A verified copy of the NoMercy marketplace index, for the media servers that still read it.

A current server reads the marketplace itself and checks every signature:

```
https://api.nomercy.tv/v1/marketplace/index.json
```

An older server still reads this file, and it checks no signature:

```
https://raw.githubusercontent.com/NoMercy-Entertainment/nomercy-plugins/master/index.json
```

So the check happens here. [`tools/build-index.py`](tools/build-index.py) runs every six
hours. It verifies each marketplace version against the keys in
[`trusted-keys.json`](trusted-keys.json) and writes only the versions that check out.

**`index.json` is generated. Do not edit it by hand.**

## Listing your plugin

Publish it on the marketplace: sign in on [nomercy.tv](https://nomercy.tv), open the developer
console and upload your source. The marketplace builds it, scans it and signs the release.
The signed release reaches this catalogue on its next run. There is nothing to submit here.

A pull request that adds another source to `sources.json` is not accepted. This catalogue
lists only versions the marketplace signed, because the servers that read it cannot check a
signature themselves.

## Hosting your own index

You do not need the marketplace or this repository. An index is one JSON file on any https
host, and a server owner can add yours by URL. It lists every version you have released:

```json
{
  "name": "Example Plugin",
  "url": "https://example.com/you/example-plugin",
  "plugins": [
    {
      "id": "1SBQT26FHF98EBRPYVRGD92CZF",
      "name": "Example Plugin",
      "description": "What this plugin does, in one line.",
      "author": "Your name",
      "projectUrl": "https://example.com/you/example-plugin",
      "versions": [
        {
          "version": "1.0.0",
          "targetAbi": "10.0",
          "downloadUrl": "https://example.com/you/example-plugin/releases/download/v1.0.0/Example.Plugin-1.0.0.zip",
          "checksum": "sha256 of that file, lowercase hex",
          "changelog": "First release.",
          "timestamp": "2026-07-30T00:00:00Z"
        }
      ]
    }
  ]
}
```

Validate it against [`schema.json`](schema.json). Let your own CI write it when you cut a
release, so it can never disagree with what you shipped. See
[Publishing a Plugin Repository](https://docs.nomercy.tv/nomercy-media-server/plugins/repository-index).

## What gets checked

The same checks run on every rebuild.

**The signature.** A version is listed only when its `signature` verifies against the key its
`kid` names. The signature covers the plugin id, the version, the `checksum`, the
`publisherId`, the `tier` and the `capabilities`, so a change to any of them fails the check.
The key must be in `trusted-keys.json`, or be endorsed by a key that is. A key the marketplace
revoked is not trusted.

**Revocations.** A version on the marketplace's signed revocation list is removed. A signed
version the marketplace stopped listing is removed too.

**Trust in the run itself.** When the keys or the revocation list cannot be read or verified,
the run fails and `index.json` stays as it is.

`id` must be your plugin's **Ulid** — twenty-six characters of Crockford base32, exactly the
id in your `plugin.json`. **It is not a GUID.** `IPlugin.Id` is a `Ulid`; this repository's
schema asked for a `uuid` until 25 August 2026 while every plugin listed used a Ulid. It is
the identity a server uses to tell an update from a different plugin, so a mismatch means
updates never land.

`downloadUrl` must be a direct https link to your plugin's **zip**, and it has to keep
working. The server fetches it, verifies it and extracts it — `PluginManager` opens the
download as a zip archive. Not a bare `.dll`: a plugin is a folder of assemblies and its
manifest, and a folder missing its dependencies fails to load with nothing said about why.

`checksum` is optional and you should publish it anyway. The server verifies the file before
anything is copied into place. Without one, the catalogue marks the version unverified and
tells the owner so in the confirmation prompt.

A version the marketplace has signed also carries `signature`, `kid` and `capabilities`, and its
plugin carries `publisherId` and `tier`. The build refuses a partial set.

### Marketplace fields (all optional)

A listing may carry these extra fields. Every one is optional, and a server that does not know
them ignores them, so an index without them stays valid.

Every URL field (`homepage`, `supportUrl`, `screenshots`, `downloadUrl`, `projectUrl`) must be an absolute `http` or `https` URL; the validator refuses other schemes. `tier` is `free` or `paid` and nothing else, because the media server reads it as an enum and a different value fails the whole repository refresh.

On the plugin:

| Field | Meaning |
| --- | --- |
| `publisherName` | The publisher's display name. `publisherId` stays the identity. |
| `price` | `{ "amount": 4.99, "currency": "EUR", "interval": "once" }`. `interval` is `once`, `month` or `year`. No `price` means free; `tier` says whether it is paid. |
| `homepage` | The plugin's own page, when it differs from `projectUrl`. |
| `supportUrl` | Where a user asks for help. |
| `screenshots` | Image URLs, in display order. |
| `categories` | Category names, no duplicates. |
| `license` | An SPDX identifier such as `MIT`. |

On a version:

| Field | Meaning |
| --- | --- |
| `minServerVersion` | The oldest media server it runs on, dotted numeric such as `0.9.0`. |

Check an index against the schema with `node tools/validate-index.mjs [index.json]`. It needs
no packages. `npm test` runs its tests, including a check of the real `index.json`.

This repository holds no binaries. A signed version downloads from the marketplace.

## What the generator will not do

**It never adds an unsigned version.** The unsigned versions in `index.json` predate signing.
They stay until the marketplace revokes them, so an older server keeps what it could install.

**It never invents.** Everything written comes from the marketplace or was already there. When
the marketplace index cannot be read, the catalogue stays as it is and the run fails.

## What being listed does not grant

Nothing. A plugin still declares its capabilities in its own manifest, still installs
disabled when it asks for more than the baseline, and still waits for the server owner to
approve what it asked for. This index is a place to find plugins, not a way around consent.
