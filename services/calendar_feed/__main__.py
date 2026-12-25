"""Administrative commands. Create prints a token once to the terminal."""
import argparse
import sys
from pathlib import Path
from . import generator, publish, sources, storage, tokens


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('--config')
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('init')
    create = commands.add_parser('create')
    create.add_argument('label')
    revoke = commands.add_parser('revoke-local', help='Revoke by id; with --publisher-directory remove the local feed for the next publish')
    revoke.add_argument('id')
    revoke.add_argument('--publisher-directory')
    commands.add_parser('list')
    export = commands.add_parser('export')
    export.add_argument('label')
    export.add_argument('output')
    export.add_argument('--fixtures')
    args = parser.parse_args(argv)
    try:
        config = sources.settings(args.config)
        path = config['token_store_path']
        if args.command == 'init':
            for target, empty in ((path, []), (config['history_path'], {})):
                with storage.transaction(target) as locked:
                    if not locked.exists():
                        storage.write(locked, empty)
            tokens.listing(path)
            generator.validate_history(storage.read(config['history_path']))
        elif args.command == 'create':
            if not sys.stdout.isatty():
                raise ValueError('Token creation requires a terminal')
            print(tokens.create(path, args.label))
        elif args.command == 'revoke-local':
            if args.publisher_directory:
                directory = Path(args.publisher_directory)
                manifest = directory / publish.MANIFEST
                with storage.transaction(manifest):
                    if manifest.is_symlink() or not manifest.is_file():
                        raise ValueError('Publisher manifest missing')
                    published = storage.read(manifest)
                    if (not isinstance(published, list) or
                            any(not isinstance(item, str) or not tokens.TOKEN.fullmatch(item)
                                for item in published)):
                        raise ValueError('Invalid publisher manifest')
                    local = [feed.stem for feed in directory.glob('*.ics')]
                    token = tokens.revoke(path, args.id, candidates=published + local)
                    (directory / (token + '.ics')).unlink(missing_ok=True)
                print('Local feed removed. Run the publisher to revoke the remote link.')
            else:
                tokens.revoke(path, args.id)
                print('Local token record updated only. Remove the feed file and run the publisher to revoke remotely.')
        elif args.command == 'list':
            import json
            print(json.dumps(tokens.listing(path)))
        elif args.command == 'export':
            if not any(r['label'] == args.label and r['revoked'] is None for r in tokens.listing(path)):
                raise ValueError('Unknown or revoked label')
            protected = [Path(config[k]).resolve() for k in
                         ('token_store_path', 'history_path', 'deny_list_path')]
            protected += [Path(str(p) + '.lock') for p in protected]
            protected += [Path(p).resolve() for p in (args.config, args.fixtures) if p]
            if Path(args.output).resolve() in protected:
                raise ValueError('Output would overwrite a store')
            if args.fixtures:
                fixture = storage.read(args.fixtures)
                body = generator.build(config, lambda _: fixture['plans'], lambda _: fixture['drafts'])
            else:
                body = generator.build(config)
            with open(args.output, 'wb') as stream:
                stream.write(body.encode('utf-8'))
            if Path(args.output).read_bytes() != body.encode('utf-8'):
                raise ValueError('Export verification failed')
        return 0
    except Exception:
        print('Calendar command failed; check configuration and local stores.', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
