// Small REST API used as the workload for the Docker-vs-native overhead study.
//
//	GET /health -> "ok"                       (isolates network + HTTP stack)
//	GET /items  -> first 20 rows of SQLite as JSON (adds a DB query + JSON encode)
//
// The database is opened read-only, so the workload is identical in every
// deployment mode and never writes to disk.
package main

import (
	"database/sql"
	"encoding/json"
	"flag"
	"fmt"
	"log"
	"net"
	"net/http"
	"os"
	"time"

	_ "modernc.org/sqlite" // pure-Go driver: keeps the binary static (CGO_ENABLED=0)
)

type item struct {
	ID    int    `json:"id"`
	Name  string `json:"name"`
	Value int    `json:"value"`
}

func main() {
	addr := flag.String("addr", ":8080", "listen address")
	dbPath := flag.String("db", "/data/items.db", "path to the SQLite database file")
	seed := flag.Bool("seed", false, "create and populate the database, then exit")
	flag.Parse()

	if *seed {
		if err := seedDB(*dbPath); err != nil {
			log.Fatalf("seed: %v", err)
		}
		log.Printf("seeded %s", *dbPath)
		return
	}

	// Open the DB and prepare the statement BEFORE listening, so that the first
	// successful /health response means the app is fully ready. Startup time in
	// the benchmark therefore includes this work in every mode.
	db, err := sql.Open("sqlite", "file:"+*dbPath+"?mode=ro")
	if err != nil {
		log.Fatalf("open db: %v", err)
	}
	defer db.Close()
	db.SetMaxOpenConns(4)
	stmt, err := db.Prepare("SELECT id, name, value FROM items ORDER BY id LIMIT 20")
	if err != nil {
		log.Fatalf("prepare: %v", err)
	}
	defer stmt.Close()

	mux := http.NewServeMux()
	mux.HandleFunc("GET /health", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/plain")
		_, _ = w.Write([]byte("ok"))
	})
	mux.HandleFunc("GET /items", func(w http.ResponseWriter, r *http.Request) {
		rows, err := stmt.QueryContext(r.Context())
		if err != nil {
			http.Error(w, "db error", http.StatusInternalServerError)
			return
		}
		defer rows.Close()
		items := make([]item, 0, 20)
		for rows.Next() {
			var it item
			if err := rows.Scan(&it.ID, &it.Name, &it.Value); err != nil {
				http.Error(w, "db error", http.StatusInternalServerError)
				return
			}
			items = append(items, it)
		}
		if err := rows.Err(); err != nil {
			http.Error(w, "db error", http.StatusInternalServerError)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(items)
	})

	ln, err := net.Listen("tcp", *addr)
	if err != nil {
		log.Fatalf("listen: %v", err)
	}
	log.Printf("listening on %s (db=%s)", ln.Addr(), *dbPath)

	srv := &http.Server{Handler: mux, ReadHeaderTimeout: 5 * time.Second}
	if err := srv.Serve(ln); err != nil {
		log.Fatalf("serve: %v", err)
	}
}

func seedDB(path string) error {
	_ = os.Remove(path)
	db, err := sql.Open("sqlite", path)
	if err != nil {
		return err
	}
	defer db.Close()

	// SQLite's default rollback-journal mode (DELETE) is kept on purpose: no
	// -wal/-shm side files, so the file is safe to open read-only.
	if _, err := db.Exec(`CREATE TABLE items (
		id    INTEGER PRIMARY KEY,
		name  TEXT    NOT NULL,
		value INTEGER NOT NULL
	)`); err != nil {
		return err
	}
	tx, err := db.Begin()
	if err != nil {
		return err
	}
	ins, err := tx.Prepare("INSERT INTO items (id, name, value) VALUES (?, ?, ?)")
	if err != nil {
		return err
	}
	defer ins.Close()
	for i := 1; i <= 1000; i++ {
		if _, err := ins.Exec(i, fmt.Sprintf("item-%04d", i), (i*7919)%1000); err != nil {
			_ = tx.Rollback()
			return err
		}
	}
	return tx.Commit()
}
