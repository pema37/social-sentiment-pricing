'use client';

// Profile Settings Page
import { Card, CardTitle } from '@/components/ui';
import { ProfileForm } from '@/components/features/settings/ProfileForm';
import { User, Calendar } from 'lucide-react';
import { useAuthStore } from '@/lib/stores/auth-store';
import { formatLocaleDate } from '@/lib/domain/dates';

export default function ProfileSettingsPage() {
  const { user } = useAuthStore();

  // 'N/A' for a created_at that is missing or does not parse, never "Invalid Date" (BUG-492).
  const formatDate = (dateString: string | undefined) =>
    formatLocaleDate(dateString, 'N/A', 'en-US', { year: 'numeric', month: 'long', day: 'numeric' });

  return (
    <div className="space-y-6">
      <ProfileForm />

      {/* Account Information */}
      <Card>
        <CardTitle>Account Information</CardTitle>
        <p className="text-sm text-gray-500 mt-1">
          Your account details
        </p>

        <div className="mt-6 space-y-4">
          <div className="flex items-center justify-between py-3 border-b border-gray-100">
            <div className="flex items-center gap-3">
              <div className="p-2 bg-gray-100 rounded-lg">
                <User className="w-4 h-4 text-gray-600" />
              </div>
              <div>
                <p className="text-sm font-medium text-gray-900">User ID</p>
                <p className="text-xs text-gray-500">Your unique identifier</p>
              </div>
            </div>
            <p className="text-sm text-gray-600 font-mono">
              {user?.id ? `${user.id.slice(0, 8)}...` : 'N/A'}
            </p>
          </div>

          <div className="flex items-center justify-between py-3 border-b border-gray-100">
            <div className="flex items-center gap-3">
              <div className="p-2 bg-gray-100 rounded-lg">
                <Calendar className="w-4 h-4 text-gray-600" />
              </div>
              <div>
                <p className="text-sm font-medium text-gray-900">Member Since</p>
                <p className="text-xs text-gray-500">Account creation date</p>
              </div>
            </div>
            <p className="text-sm text-gray-600">
              {formatDate(user?.created_at)}
            </p>
          </div>

          <div className="flex items-center justify-between py-3">
            <div className="flex items-center gap-3">
              <div className={`p-2 rounded-lg ${user?.is_active ? 'bg-green-100' : 'bg-red-100'}`}>
                <div className={`w-2 h-2 rounded-full ${user?.is_active ? 'bg-green-500' : 'bg-red-500'}`} />
              </div>
              <div>
                <p className="text-sm font-medium text-gray-900">Account Status</p>
                <p className="text-xs text-gray-500">Current account state</p>
              </div>
            </div>
            <span
              className={`text-sm px-2 py-1 rounded-full ${
                user?.is_active
                  ? 'bg-green-100 text-green-700'
                  : 'bg-red-100 text-red-700'
              }`}
            >
              {user?.is_active ? 'Active' : 'Inactive'}
            </span>
          </div>
        </div>
      </Card>
    </div>
  );
}
