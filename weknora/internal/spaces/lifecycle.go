package spaces

import (
	"context"
	"errors"
	"fmt"
	"strings"
	"time"

	"github.com/Tencent/WeKnora/internal/types"
	"gorm.io/gorm"
	"gorm.io/gorm/clause"
)

// Archiving freezes collaborative content without removing its readers.
// Ownership and membership administration remain available for handover.
type SpaceState struct {
	SpaceID   string `gorm:"primaryKey;type:varchar(36)"`
	Archived  bool
	UpdatedAt time.Time
}

func (SpaceState) TableName() string { return "solex_space_state" }
func (s *Service) archived(ctx context.Context, db *gorm.DB, id string) (bool, error) {
	var state SpaceState
	err := db.WithContext(ctx).First(&state, "space_id=?", id).Error
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return false, nil
	}
	if err != nil {
		return false, fmt.Errorf("read space archive state: %w", err)
	}
	return state.Archived, nil
}
func (s *Service) requireWritableSpace(ctx context.Context, db *gorm.DB, id string) error {
	archived, err := s.archived(ctx, db, id)
	if err != nil {
		return err
	}
	if archived {
		return fmt.Errorf("%w: 空间已归档，请先恢复空间", ErrConflict)
	}
	return nil
}
func (s *Service) Archive(ctx context.Context, id string, archived bool) error {
	u, e := s.actor(ctx)
	if e != nil {
		return e
	}
	return s.db.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		if _, e := s.member(ctx, tx, id, u.ID, 4); e != nil {
			return e
		}
		row := SpaceState{SpaceID: id, Archived: archived, UpdatedAt: time.Now().UTC()}
		if e := tx.Clauses(clause.OnConflict{UpdateAll: true}).Create(&row).Error; e != nil {
			return e
		}
		action := "space.reopened"
		if archived {
			action = "space.archived"
		}
		return s.event(ctx, tx, id, u.ID, action, id)
	})
}

// Administrators recover collaboration ownership only after an account has
// been disabled. This endpoint never returns private documents or chat data.
type HandoverSpace struct {
	Space
	OwnerName string `json:"owner_name"`
}

func (s *Service) OrphanedSpaces(ctx context.Context) ([]HandoverSpace, error) {
	u, e := s.actor(ctx)
	if e != nil || !u.IsSystemAdmin {
		return nil, ErrForbidden
	}
	rows := []HandoverSpace{}
	e = s.handoverSpacesQuery(ctx, "", true).Scan(&rows).Error
	return rows, e
}
func (s *Service) AdminHandover(ctx context.Context, id, target string, expectedOwner ...string) error {
	u, e := s.actor(ctx)
	if e != nil || !u.IsSystemAdmin {
		return ErrForbidden
	}
	return s.db.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		var org types.Organization
		if e := tx.Clauses(clause.Locking{Strength: "UPDATE"}).First(&org, "id=?", id).Error; e != nil {
			return ErrNotFound
		}
		if len(expectedOwner) > 0 && expectedOwner[0] != "" && org.OwnerID != expectedOwner[0] {
			return fmt.Errorf("%w: 空间所有者已变化，请刷新交接清单", ErrConflict)
		}
		var old types.User
		if e := tx.Unscoped().Clauses(clause.Locking{Strength: "UPDATE"}).First(&old, "id=?", org.OwnerID).Error; e != nil {
			return e
		}
		if old.IsActive && !old.DeletedAt.Valid {
			return fmt.Errorf("%w: 有效账号应自行移交空间", ErrInvalid)
		}
		var next types.User
		if e := tx.First(&next, "id=? AND is_active=?", target, true).Error; e != nil {
			return ErrNotFound
		}
		if e := tx.Model(&types.SpaceMember{}).Where("space_id=? AND role='owner'", id).Update("role", "admin").Error; e != nil {
			return e
		}
		m := types.SpaceMember{SpaceID: id, UserID: target, Role: "owner", JoinedAt: time.Now().UTC()}
		if e := tx.Clauses(clause.OnConflict{Columns: []clause.Column{{Name: "space_id"}, {Name: "user_id"}}, DoUpdates: clause.Assignments(map[string]any{"role": "owner"})}).Create(&m).Error; e != nil {
			return e
		}
		if e := tx.Model(&org).Updates(map[string]any{"owner_id": target, "owner_tenant_id": next.TenantID, "updated_at": time.Now().UTC()}).Error; e != nil {
			return e
		}
		return s.event(ctx, tx, id, u.ID, "space.admin_handover", target)
	})
}

func (s *Service) RequireAccountDeletionReady(ctx context.Context, id string) error {
	var n int64
	if e := s.db.WithContext(ctx).Model(&types.Organization{}).Where("owner_id=?", id).Count(&n).Error; e != nil {
		return e
	}
	if n > 0 {
		return fmt.Errorf("%w: 请先移交该账号的共享空间", ErrConflict)
	}
	if e := s.db.WithContext(ctx).Model(&types.SpaceResource{}).Where("owner_user_id=?", id).Count(&n).Error; e != nil {
		return e
	}
	if n > 0 {
		return fmt.Errorf("%w: 请先处理该账号的个人资源；可先停用账号", ErrConflict)
	}
	return nil
}

func (s *Service) PendingInvitations(ctx context.Context, id string) ([]types.SpaceInvitation, error) {
	u, e := s.actor(ctx)
	if e != nil {
		return nil, e
	}
	if _, e = s.member(ctx, s.db, id, u.ID, 3); e != nil {
		return nil, e
	}
	rows := []types.SpaceInvitation{}
	e = s.db.WithContext(ctx).Where("space_id=? AND status='pending' AND expires_at>?", id, time.Now()).Find(&rows).Error
	return rows, e
}
func (s *Service) CancelInvitation(ctx context.Context, id string) error {
	u, e := s.actor(ctx)
	if e != nil {
		return e
	}
	return s.db.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		var row types.SpaceInvitation
		if e := tx.Clauses(clause.Locking{Strength: "UPDATE"}).First(&row, "id=? AND status='pending'", id).Error; e != nil {
			return ErrNotFound
		}
		if !strings.EqualFold(row.Email, u.Email) {
			if _, e := s.member(ctx, tx, row.SpaceID, u.ID, 3); e != nil {
				return e
			}
		}
		return tx.Model(&row).Update("status", "revoked").Error
	})
}

// Ready prevents enabling account-sharing against an unconverted database.
func (s *Service) Ready(ctx context.Context) bool {
	var n int64
	return s.db.WithContext(ctx).Table("solex_space_migration_state").Where("id=1 AND completed_at IS NOT NULL").Count(&n).Error == nil && n == 1
}

type SharedHandover struct {
	Kind           string `json:"kind"`
	ResourceID     string `json:"resource_id"`
	SourceTenantID uint64 `json:"source_tenant_id"`
	SpaceID        string `json:"space_id"`
	SpaceName      string `json:"space_name"`
	OwnerName      string `json:"owner_name"`
	OwnerUserID    string `json:"owner_user_id"`
	Name           string `json:"name"`
}

func (s *Service) OrphanedSharedResources(ctx context.Context) ([]SharedHandover, error) {
	u, e := s.actor(ctx)
	if e != nil || !u.IsSystemAdmin {
		return nil, ErrForbidden
	}
	return s.sharedHandovers(ctx, "", true)
}

func (s *Service) AdminResourceHandover(ctx context.Context, kind, id string, tenant uint64, target string, expectedOwner ...string) error {
	u, e := s.actor(ctx)
	if e != nil || !u.IsSystemAdmin {
		return ErrForbidden
	}
	return s.db.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		if e := lockResource(ctx, tx, kind, id, tenant); e != nil {
			return e
		}
		var r types.SpaceResource
		if e := tx.First(&r, "kind=? AND resource_id=? AND source_tenant_id=?", kind, id, tenant).Error; e != nil {
			return ErrNotFound
		}
		if len(expectedOwner) > 0 && expectedOwner[0] != "" && r.OwnerUserID != expectedOwner[0] {
			return fmt.Errorf("%w: 原件所有者已变化，请刷新交接清单", ErrConflict)
		}
		var owner types.User
		if r.OwnerUserID == "" {
			return ErrInvalid
		}
		if e := tx.Unscoped().Clauses(clause.Locking{Strength: "UPDATE"}).First(&owner, "id=?", r.OwnerUserID).Error; e != nil {
			return ErrNotFound
		}
		if owner.IsActive && !owner.DeletedAt.Valid {
			return ErrForbidden
		}
		// Recovery may retain this team's existing shared asset, never expose a
		// previously private resource or grant it to an unrelated team.
		var grant types.SpaceGrant
		if e := tx.First(&grant, "kind=? AND resource_id=? AND source_tenant_id=? AND space_id=?", kind, id, tenant, target).Error; e != nil {
			return ErrForbidden
		}
		var org types.Organization
		if e := tx.First(&org, "id=?", target).Error; e != nil {
			return ErrNotFound
		}
		if kind == "agent" {
			if e := New(tx).validateAgentPublication(ctx, target, id, tenant); e != nil {
				return e
			}
		}
		if e := tx.Model(&r).Updates(map[string]any{"owner_user_id": "", "owner_space_id": target, "created_at": time.Now().UTC()}).Error; e != nil {
			return e
		}
		return s.event(ctx, tx, target, u.ID, "resource.admin_handover", kind+":"+id)
	})
}
