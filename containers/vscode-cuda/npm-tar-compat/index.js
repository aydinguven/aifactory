'use strict'
// The part of the node-tar 7 API that npm 11 and 12 use, on node-tar 8.
//
// npm still depends on tar ^7, whose 7.x line has known extraction and
// parsing vulnerabilities that are fixed only in tar 8. tar 8 changed its API
// (web streams, promises, Response-like entries), so npm cannot load it
// directly. The images replace npm's bundled tar with this module, and every
// archive is read, listed, extracted and written by tar 8 (bundled under
// ./node_modules/tar). Only the calls npm makes are provided:
//
// - x()/extract() with no file: a writable stream that emits 'end' once the
//   extraction has finished (pacote). With a file: tar 8's promise
//   (node-gyp).
// - t()/list() with no file: a sink that parses synchronously on end(), as
//   the Minipass-based parser did (npm pack/publish, npm stage download,
//   libnpmdiff). Entries emit 'data' and 'end', and have concat() and
//   resume().
// - c()/create() with no file: a Node.js readable stream with concat()
//   (pacote, libnpmdiff).
//
// Anything else throws, so an unexpected caller fails loudly.

const { EventEmitter } = require('node:events')
const { Readable, Writable, PassThrough } = require('node:stream')
const path = require('node:path')

const tar = require(path.join(__dirname, 'node_modules', 'tar'))

const unsupported = what => {
  throw new TypeError(`tar (npm compatibility layer for tar 8): ${what} is not supported`)
}

const checkCall = (name, opts, files, cb) => {
  if (typeof files === 'function' || typeof cb === 'function') {
    unsupported(`${name}() with a callback`)
  }
  if (opts && opts.sync) {
    unsupported(`${name}() with sync: true`)
  }
}

// tar 7 skipped an entry when filter() returned any falsy value.
const wrapFilter = filter =>
  typeof filter === 'function' ? (p, e) => !!filter(p, e) : undefined

const extract = (opts = {}, files) => {
  checkCall('extract', opts, files)
  const options = { ...opts, filter: wrapFilter(opts.filter) }
  if (options.file || options.f) {
    return tar.extract(options, files)
  }

  // tar 8 stops reading at the end-of-archive blocks and then destroys its
  // input (with an abort error that only means "no more data wanted"). The
  // rest of the source, such as gzip padding, must still flow to its end,
  // because the caller verifies the integrity of the whole stream; so once
  // the input is gone, writes are accepted and dropped. Extraction errors
  // come from the promise, not from the input.
  const input = new PassThrough()
  input.on('error', () => {})
  let settled = false
  const sink = new Writable({
    write (chunk, encoding, done) {
      if (input.destroyed || input.write(chunk)) {
        done()
        return
      }
      const resume = () => {
        input.off('drain', resume)
        input.off('close', resume)
        done()
      }
      input.on('drain', resume)
      input.on('close', resume)
    },
    final (done) {
      if (!input.destroyed) {
        input.end()
      }
      result.then(() => done(), done)
    },
    destroy (err, done) {
      if (!settled) {
        input.destroy()
      }
      done(err)
    },
  })
  const result = tar.extract({ ...options, input }, files)
  result.then(
    () => {
      settled = true
    },
    err => {
      settled = true
      sink.destroy(err)
    }
  )
  // tar 7's Unpack was a Minipass stream and emitted 'end' when the work was
  // done; npm (pacote) waits for it.
  sink.once('finish', () => sink.emit('end'))
  return sink
}

class Entry extends EventEmitter {
  #entry
  #bytes = null
  #ignored = false

  constructor (entry) {
    super()
    this.#entry = entry
    for (const key of ['path', 'type', 'size', 'mode', 'mtime', 'atime',
      'ctime', 'uid', 'gid', 'uname', 'gname', 'linkpath', 'devmaj',
      'devmin', 'header', 'extended', 'globalExtended']) {
      this[key] = entry[key]
    }
  }

  #read () {
    if (this.#bytes === null) {
      this.#bytes = Buffer.from(this.#entry.bytes())
    }
    return this.#bytes
  }

  concat () {
    return Promise.resolve(this.#read())
  }

  resume () {
    this.#ignored = true
    return this
  }

  // Called after onentry(): deliver the body to 'data' listeners, as the
  // Minipass entry did while the archive was parsed.
  flush () {
    if (this.#ignored && this.listenerCount('data') === 0) {
      return
    }
    if (this.listenerCount('data') > 0 || this.listenerCount('end') > 0) {
      const bytes = this.#read()
      if (bytes.length) {
        this.emit('data', bytes)
      }
      this.emit('end')
    }
  }
}

class ListSink extends EventEmitter {
  #opts
  #files
  #chunks = []
  #ended = false

  constructor (opts, files) {
    super()
    this.#opts = opts
    this.#files = files
  }

  write (chunk) {
    if (this.#ended) {
      this.emit('error', new Error('write after end'))
      return false
    }
    this.#chunks.push(Buffer.from(chunk))
    return true
  }

  end (chunk) {
    if (typeof chunk === 'function') {
      chunk = undefined
    }
    if (chunk) {
      this.write(chunk)
    }
    if (this.#ended) {
      return this
    }
    this.#ended = true
    try {
      this.#parse(Buffer.concat(this.#chunks))
    } catch (err) {
      this.emit('error', err)
      return this
    }
    this.emit('prefinish')
    this.emit('finish')
    this.emit('end')
    this.emit('close')
    return this
  }

  #parse (bytes) {
    const opts = this.#opts
    const onentry = opts.onentry || opts.onReadEntry || opts.onEntry
    const filter = opts.filter
    const files = this.#files && this.#files.length
      ? this.#files.map(f => f.replace(/\/+$/, ''))
      : null
    const { onwarn, strict, maxMetaEntrySize, maxDecompressionRatio } = opts
    const entries = tar.entriesSync(bytes, {
      onwarn, strict, maxMetaEntrySize, maxDecompressionRatio,
    })
    for (const raw of entries) {
      if (files && !files.some(f => raw.path === f || raw.path.startsWith(`${f}/`))) {
        continue
      }
      const entry = new Entry(raw)
      if (typeof filter === 'function' && !filter(entry.path, entry)) {
        continue
      }
      if (typeof onentry === 'function') {
        onentry(entry)
      }
      entry.flush()
    }
  }
}

const list = (opts = {}, files) => {
  checkCall('list', opts, files)
  if (opts.file || opts.f) {
    unsupported('list() with a file')
  }
  return new ListSink(opts, files)
}

const create = (opts = {}, files) => {
  checkCall('create', opts, files)
  const options = { ...opts, filter: wrapFilter(opts.filter) }
  if (options.file || options.f) {
    return tar.create(options, files)
  }
  const stream = Readable.fromWeb(tar.create(options, files))
  stream.concat = async () => Buffer.concat(await stream.toArray())
  return stream
}

module.exports = {
  x: extract,
  extract,
  t: list,
  list,
  c: create,
  create,
}
